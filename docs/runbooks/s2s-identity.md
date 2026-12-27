# S2S identities from projected ServiceAccount tokens: owner runbook

Owner-only steps for activating secretless service identities (the harness authenticating to
gatekeeper with its pod's projected token). The design, phases and rationale are in
[`plans/2026-10-06-s2s-identity-openbao-plan.md`](../../plans/2026-10-06-s2s-identity-openbao-plan.md);
this page is the checklist and does not repeat them. The DSN side (Phase 1) is in
[`infra-pg.md`](infra-pg.md), section "strive-pg (the PLATFORM's cluster ...)".

Nothing here is done by automation or by a dev worker, with one exception: the in-cluster probe
Job (Phase 4, "In-cluster Job") re-runs the per-replica probes when a PR bumps its revision, and a
dev worker reads its logs. Do not activate (Phase 4) until D1, Phase 0 and D2/D3 below are complete
and recorded.

## Reference: the TokenReview rule in force

How gatekeeper's `TokenReviewVerifier` (platform `infra/gatekeeper/src/app/gatekeeper/tokenreview_verifier.py`)
turns a TokenReview into a response for an `auth_method: k8s` client. It is the signed plan's rule: the
execution-time amendment that made a `status.error` refusal a 401 was WITHDRAWN. Read probe output and
the `gatekeeper_tokenreview_*` metrics against this table.

| What gatekeeper saw | Response | Cached |
|---|---|---|
| Prechecks fail on the UNVERIFIED token: not a three-part JWT, the audience is missing, `sub` is not the entry's `k8s_subject`, or `exp` is past | generic 401, no API call | no |
| A 2xx review with a non-empty (or non-string) `status.error`, checked BEFORE `authenticated`, even when `authenticated=true` | **503** `temporarily_unavailable` with `Retry-After` | **never** |
| A non-2xx from the API (including its own 401, 403 and 429), a transport error, a timeout, a malformed body, an unreadable own token, or limiter saturation | 503 with `Retry-After` | never |
| A completed review with EMPTY `status.error` and `authenticated` false or omitted, or the audience missing from `status.audiences` | generic 401 (the body an unknown client gets) | negative, per (token, `client_id`), at most 10 s |
| A completed review that is authenticated, with the audience present, but `status.user.username` is not the entry's `k8s_subject` | 403 `unauthorized_client` | negative, same key and TTL |
| A completed review that is authenticated, with the audience present and a matching username | success | positive, per token, at most 60 s and never past the token's `exp` |

- **Why a refusal with `status.error` is a 503.** For a genuine client it is almost always a transient
  authenticator failure. The harness retries a 503 and treats a 401 as final, and a 503 still denies a
  forged or revoked token.
- **Only a completed review is cached.** A 503 never writes or extends a cache entry. A negative entry
  answers without an API call or a limiter slot. Every positive hit re-binds the REQUESTED `client_id`
  (the reviewed username must equal that entry's `k8s_subject`), and `exp` is rechecked after the
  review and on every hit: a token that expired meanwhile is the generic 401 and is not cached.
- **Single-flight.** Concurrent misses for the same token share ONE review (keyed by the token digest;
  only the leader takes a limiter slot, and nothing queues). A waiter binds its OWN `client_id` to the
  shared identity: a shared 503 is the waiter's 503, and a shared refusal is its generic 401 or 403,
  negatively cached under its own key.
- **The 403 is not reachable live.** The `sub` precheck refuses a mismatched subject first, so only a
  mocked review produces it.
- **Metrics.** `gatekeeper_tokenreview_total{outcome}` counts `authenticated`, `refused`, `mismatch` and
  `unavailable` (the 503s) for reviews past the caches and the limiter;
  `gatekeeper_tokenreview_limited_total` counts saturation; `gatekeeper_tokenreview_cache_total{cache,result}`
  counts `positive`/`negative` hits and misses.

## D1. Identity split (Phase 0 step 1): DONE 2026-10-06

Before D1, dev workers authenticated to Gitea as `chifor`, the owner: `ansible/roles/dev_worker/defaults/main.yml`
had `dev_worker_gitea_user: chifor`, and the PAT is OpenBao `af/dev-workers/common` field
`gitea_pat`, seeded from SOPS `kubernetes/apps/infrastructure/security/openbao/devworker-seeds.sops.yaml`
(see [`openbao-dev-workers.md`](openbao-dev-workers.md)). A worker could therefore merge as the owner,
which defeats any owner-review gate. The split was executed on 2026-10-06.

### What was done

- Gitea user `dev-worker-bot` (non-admin), created in-pod with `gitea admin user create`.
- Org team `automation` (id 37): write on every unit (external units read), never admin, all repos,
  can create org repos. `dev-worker-bot` is its only member.
- Bot tokens `dev-workers-20261006`, `dev-workers-package-20261006` and
  `dev-workers-repo-create-20261006`, minted with
  `gitea admin user generate-access-token --username dev-worker-bot ... --raw`.
- ailab #1090:
  - re-encrypted `devworker-seeds.sops.yaml` (three fields) and `ansible/secrets/dev-worker.sops.yaml`
    (`dev_worker_gitea_token`);
  - set `dev_worker_gitea_user: dev-worker-bot`;
  - added `dev-worker-bot` to `pr_reviewer_merge_authors`.
- Converge order: reviewers first, then workers; the provision Job was re-run.
- An out-of-band `~/.gitconfig` `credential.https://git.chifor.me.username chifor` existed on the
  workers. It was repointed to `dev-worker-bot`, and ansible now owns it on both credential paths
  (`ansible/roles/dev_worker/tasks/pin_gitea_username.yml`).
- Revoked the `chifor` tokens with ids 2, 4, 207 and 276 (by deleting the DB rows). The old tokens
  were proven to return 401.
- `.12`/`.13` presented changed SSH host keys and were not touched. Resolved: the dev-worker-5 and
  dev-worker-6 slots were retired on 2026-09-23 and 2026-09-21. Those addresses now belong to the
  cloudlab CI runner `cloud-ci-13` (6113) and the operator VM `operator-1` (4210; `.13` was the
  cloudlab runner `cloud-ci-9` until its retirement on 2026-12-27), as `docs/network-plan.md`
  records. The fleet is `dev-worker-1..4` on `.8`–`.11`.
- Known effects, both by design: the owner-ack `approve-pin` flow on platform can no longer be
  posted as the owner by a worker, and "merge as chifor from a worker" no longer works. The owner
  acknowledges and merges in person, from a non-shared login.

### Rotation / re-do procedure

This rotates the SHARED `dev-worker-bot` tokens in `af/dev-workers/common`, which stay until Phase 5 of
`plans/2026-10-11-worker-identities-plan.md`. A per-slot `dev-worker-N-bot` is enrolled and rotated by
§ "Enrol a worker identity" below.

1. As Gitea site admin, create a NON-admin user (`dev-worker-bot`) and put it in the org team
   `automation` (write on the repos the workers need; never admin, never owner).
2. Mint THREE tokens for that user, one per field of `af/dev-workers/common` (`gitea_pat`,
   `gitea_repo_pat`, `gitea_package_pat`), each with the scopes `openbao-dev-workers.md` lists for that
   field (`gitea admin user generate-access-token --username dev-worker-bot ... --raw`, run in the
   Gitea pod). Keep the values out of the terminal history and out of git.
3. Replace the seed, ALL THREE fields. Either edit the SOPS seed (owner-only; age key in
   `kubernetes/infra/_out/age.agekey`; the `common.json` value of
   `kubernetes/apps/infrastructure/security/openbao/devworker-seeds.sops.yaml` carries all three; the
   snippet in `openbao-dev-workers.md` substitutes `gitea_pat` only, so change the other two with
   `sops` as well), or patch the live path, one field per call with the value on stdin:
   ```sh
   for f in gitea_pat gitea_repo_pat gitea_package_pat; do
     printf '%s (new token, not echoed): ' "$f" >&2; IFS= read -rs v; echo >&2
     printf '%s' "$v" | bao kv patch -mount=af dev-workers/common "$f=-"
   done; unset v
   ```
   Do the SOPS edit too, or the next seed run restores the old values. There is no second copy to update
   any more: the companion dev_worker PR (`feat/worker-identities-dev-worker`) removes the SOPS
   git-credential path and the `dev_worker_gitea_token` key from `ansible/secrets/dev-worker.sops.yaml`.
4. Ensure `dev_worker_gitea_user: dev-worker-bot` (`ansible/roles/dev_worker/defaults/main.yml`, or
   group/host vars) and converge: reviewers first, then workers (`just dev-workers`, see
   [`dev-workers.md`](dev-workers.md)). Run it twice; the second run should report near-zero `changed`.
5. Verify on a worker, per the smoke test in `openbao-dev-workers.md` section (g):
   `for f in gitea_pat gitea_repo_pat gitea_package_pat; do printf '%s ' $f; cred get common $f | wc -c; done`
   (lengths only, all three non-zero), `ls -l ~/.git-credentials` (0600), and
   `git ls-remote https://git.chifor.me/cchifor/ailab.git HEAD`. Then confirm the identity of ALL
   THREE tokens (each was minted with `read:user`):
   `for f in gitea_pat gitea_repo_pat gitea_package_pat; do printf '%s ' $f; cred exec common $f T -- sh -c 'curl -s -H "Authorization: token $T" https://git.chifor.me/api/v1/user' | python3 -c 'import sys,json; u=json.load(sys.stdin); print(u["login"], "is_admin=%s" % u["is_admin"])'; done`
   Every line must show `dev-worker-bot is_admin=False` (the token itself is never printed).
6. **Revoke the `chifor` tokens that the workers held** (all three, one per field; Gitea UI as
   `chifor`: Settings, Applications, or delete the DB rows) and any other owner token copied to
   workers. Confirm each old token now gets 401.

## Enrol a worker identity (one Gitea account per credential holder)

One Gitea account per machine or slot that holds its own token, never per agent session: sessions on one
machine share its credential store, so they are attributed in-band (commit trailers, run markers) instead.
The account name belongs to the slot (`dev-worker-N-bot`; a homelab claude-worker would be
`claude-worker-<n>-bot`). Design: `plans/2026-10-11-worker-identities-plan.md`, Phase 2.

**Done for `dev-worker-1-bot` … `dev-worker-4-bot` on 2026-10-11** (ids 91–94, team `automation`, tokens
`dw<N>-git|repo|pkg-20261011` seeded by #1248 into `af/dev-workers/dev-worker-N`). One deliberate
deviation from the plan: `dev-worker-bot`'s explicit **admin** collaboration on `dsh-acp-plus` was not
copied, because a repository admin can edit that repository's reviewer-only branch protection; team
`automation` already gives write there. See `owner-credentials.md` for the follow-up on `dev-worker-bot`'s
own grant.

**Who writes what.** The operator runs the ceremony from the workstation, with cluster-admin `kubectl
exec` into the Gitea pod and the infra-pg primary, and the SOPS age key. The `openbao-devworker-provision`
Job writes OpenBao from the seed. No AppRole, policy or `k8stoken-sync` change is needed: each worker
policy already reads its own `af/dev-workers/<host>`.

Run it in WSL bash (for `/dev/shm`), from the repo root. Shared setup:

```bash
K="kubectl --context admin@ai"
N=5; U=dev-worker-$N-bot                             # the slot being enrolled
GP=$($K -n gitea get pod -l app.kubernetes.io/name=gitea,app.kubernetes.io/instance=gitea \
  --field-selector=status.phase=Running -o name | head -1); GP=${GP#pod/}
DB=$($K -n databases get pod -l cnpg.io/cluster=infra-pg,cnpg.io/instanceRole=primary -o name | head -1); DB=${DB#pod/}
sql() { $K -n databases exec -i "$DB" -c postgres -- psql -U postgres -d gitea -tA -v ON_ERROR_STOP=1 -f -; }
UIDQ="(select id from \"user\" where name='$U')"
```

1. **Create the user.** `--random-password` PRINTS the password, so stdout is discarded and only the exit
   status is read. The password is never used; the account logs in only by token.

   ```bash
   $K -n gitea exec "$GP" -c gitea -- gitea admin user create --username "$U" \
     --email "$U@noreply.git.chifor.me" --random-password --must-change-password=false >/dev/null \
     && echo created || echo "CREATE FAILED"
   ```

2. **Read the flags back from the database before any token exists.** The API refuses token auth for a
   must-change-password or prohibit-login account, so a wrong flag shows up later as a mysterious 401.

   ```bash
   printf '%s\n' "select id, name, is_active, must_change_password, prohibit_login, is_admin, is_restricted, visibility
     from \"user\" where name in ('dev-worker-bot', '$U') order by id;" | sql
   ```

   Expect `is_active=t`, `must_change_password=f`, `prohibit_login=f`, `is_admin=f`, `is_restricted=f`, and
   the same `visibility` as `dev-worker-bot`. `prohibit_login` is set only at retirement.

3. **Team `automation` (id 37), with a one-shot owner token.** Parity, not a new grant: it is the only team
   `dev-worker-bot` is in. Add no branch-protection whitelist entry (none names `dev-worker-bot`) and no
   admin collaboration anywhere.

   ```bash
   OT=owner-op-enrol-$U-$(date -u +%Y%m%d%H%M%S)
   T=$($K -n gitea exec "$GP" -c gitea -- gitea admin user generate-access-token --username chifor \
     --token-name "$OT" --scopes write:organization --raw 2>/dev/null | tr -d '\r\n')
   printf 'Authorization: token %s\n' "$T" | curl -q -sS --proto =https -o /dev/null -w '%{http_code}\n' \
     -X PUT -H @- "https://git.chifor.me/api/v1/teams/37/members/$U"            # expect 204
   printf "delete from access_token where uid=(select id from \"user\" where name='chifor') and name='%s';\n" "$OT" | sql
   printf 'Authorization: token %s\n' "$T" | curl -q -sS --proto =https -o /dev/null -w '%{http_code}\n' \
     -H @- https://git.chifor.me/api/v1/user                                     # expect 401
   unset T
   printf '%s\n' "select team_id from team_user where uid=(select id from \"user\" where name='$U');" | sql   # expect 37 only
   ```

4. **Mint the three tokens into shell variables only** (same scopes as the shared three,
   `openbao-dev-workers.md` § the token table). Every name carries this ceremony's own operation id,
   `dw<N>-<kind>-<UTC YYYYMMDDHHMMSS>`, so a same-day retry or rotation never reuses a name. The live
   tokens minted on 2026-10-11 are `dw<N>-<kind>-20261011`; both forms are valid, and the plan's Phase 5
   naming alarm must accept `^dw<N>-(git|repo|pkg)-[0-9]{8}([0-9]{6})?$`. If a name already exists, or
   a mint returns no token, STOP: never delete a token to make room. The ceremony RECORDS the exact names
   it minted and their token ids; every later delete names those ids, never a pattern.

   ```bash
   OP=$(date -u +%Y%m%d%H%M%S); MINTED=""
   printf '%s\n' "select name from access_token where uid=$UIDQ and name like '%-$OP';" | sql   # expect nothing
   mint() {   # mint KIND SCOPES VAR: the token into VAR, and its exact name into MINTED only if it came back
     local v; v=$($K -n gitea exec "$GP" -c gitea -- gitea admin user generate-access-token --username "$U" \
       --token-name "dw$N-$1-$OP" --scopes "$2" --raw 2>/dev/null | tr -d '\r\n')
     [[ $v =~ ^[0-9a-f]{40}$ ]] || { echo "mint dw$N-$1-$OP FAILED: STOP"; return 1; }
     printf -v "$3" '%s' "$v"; MINTED="${MINTED:+$MINTED,}'dw$N-$1-$OP'"
   }
   mint git write:repository,write:issue,read:organization,read:user TG &&
     mint repo write:organization,write:repository,read:user TR &&
     mint pkg write:package,read:repository,read:user TP
   MINTED_IDS=$(printf '%s\n' "select string_agg(id::text, ',' order by id) from access_token
     where uid=$UIDQ and name in (${MINTED:-''});" | sql)
   echo "minted: $MINTED  ids: $MINTED_IDS"         # RECORD both (not secrets); run this even after a FAILED
   for v in "$TG" "$TR" "$TP"; do                   # record these prefixes: step 8 compares against them
     [[ $v =~ ^[0-9a-f]{40}$ ]] && printf '%s' "$v" | sha256sum | cut -c1-12 || echo BAD; done
   ```

   The `like` in the first line only READS (it proves this operation id is unused); nothing is ever
   deleted by pattern. After a FAILED mint, delete exactly `$MINTED_IDS` as in step 5 and start again
   with a new operation id.

5. **Write all three into the seed in ONE `sops edit`**, so there is never a partial document. Not `sops
   set`: the key `dev-worker-N.json` holds a JSON document as one YAML string, which `sops set` cannot
   address a field inside, and `sops set` takes the value as an argument. Instead `EDITOR` is a patch shim
   that reads the tokens from its stdin (`printf` is a shell builtin, so no value reaches any argv), and
   `TMPDIR=/dev/shm` keeps sops' decrypted temp file in RAM. sops shlex-splits `EDITOR` and appends the
   temp file as the LAST argument. The shim refuses, and sops then writes nothing, unless exactly that one
   key changes and only its three gitea fields. The key must already exist in the seed (a new slot adds
   `dev-worker-N.json` first, `openbao-dev-workers.md` § adding a worker).

   ```bash
   cat > /dev/shm/wi-seed-patch.py <<'PY'
   import json, re, sys
   import yaml

   FIELDS = ("gitea_pat", "gitea_repo_pat", "gitea_package_pat")


   def main(key, path):
       if not re.fullmatch(r"[a-z0-9-]+\.json", key) or key == "common.json":
           return "refusing: %r is not a per-slot seed key" % key
       toks = sys.stdin.read().split("\n")[:3]
       if len(toks) != 3 or not all(re.fullmatch(r"[0-9a-f]{40}", t) for t in toks):
           return "refusing: expected three 40-hex tokens on stdin"
       src = open(path, encoding="utf-8").read()
       before = yaml.safe_load(src)
       if key not in (before.get("stringData") or {}):
           return "refusing: no stringData key %s" % key
       old = json.loads(before["stringData"][key])
       lines = src.split("\n")
       hits = [n for n, ln in enumerate(lines) if re.match(r"^\s+" + re.escape(key) + r":(\s|$)", ln)]
       if len(hits) != 1:
           return "refusing: %d lines for %s" % (len(hits), key)
       i = j = hits[0]
       indent, rest = re.match(r"^(\s+)" + re.escape(key) + r":\s*(.*)$", lines[i]).groups()
       j += 1
       if rest[:1] in ("|", ">"):                # a block scalar: take its indented lines too
           while j < len(lines) and (not lines[j].strip()
                                     or len(lines[j]) - len(lines[j].lstrip()) > len(indent)):
               j += 1
       elif yaml.safe_load("v: " + rest)["v"] != before["stringData"][key]:
           return "refusing: %s spans lines in a form this shim does not rewrite" % key
       doc = dict(old, **dict(zip(FIELDS, toks)))
       lines[i:j] = [indent + key + ": " + json.dumps(json.dumps(doc))]
       out = "\n".join(lines)
       out += "" if out.endswith("\n") else "\n"
       want = dict(before, stringData=dict(before["stringData"], **{key: json.dumps(doc)}))
       if yaml.safe_load(out) != want:
           return "refusing: the edit would change more than this one value"
       open(path, "w", encoding="utf-8", newline="\n").write(out)
       print("%s: %s" % (key, ", ".join("%s len %d" % (f, len(t)) for f, t in zip(FIELDS, toks))),
             file=sys.stderr)
       return 0


   try:
       sys.exit(main(sys.argv[1], sys.argv[-1]))
   except Exception as e:                        # never echo a parser's view of the plaintext
       sys.exit("refusing: %s" % type(e).__name__)
   PY
   export SOPS_AGE_KEY_FILE="$(cd "$(git rev-parse --git-common-dir)/.." && pwd -P)/kubernetes/infra/_out/age.agekey"
   SEEDS=kubernetes/apps/infrastructure/security/openbao/devworker-seeds.sops.yaml
   printf '%s\n%s\n%s\n' "$TG" "$TR" "$TP" \
     | TMPDIR=/dev/shm EDITOR="python3 /dev/shm/wi-seed-patch.py dev-worker-$N.json" sops edit "$SEEDS"
   unset TG TR TP
   ```

   If the edit failed, the minted tokens are live but stored nowhere: delete exactly the recorded ids at
   once, prove they are gone, and start again at step 4 with a new operation id. Never leave an unrecorded
   live token, and never delete by a name pattern: it could reach the working tokens.

   ```bash
   printf '%s\n' "delete from access_token where uid=$UIDQ and id in ($MINTED_IDS);" | sql
   printf '%s\n' "select count(*) from access_token where id in ($MINTED_IDS);" | sql        # expect 0
   ```

6. **Verify the seed in memory**, printing field names, lengths and short hashes only. Run the same command
   before step 5 too: every field other than the three must keep its hash.

   ```bash
   sops -d --extract "[\"stringData\"][\"dev-worker-$N.json\"]" "$SEEDS" | python3 -c '
   import hashlib, json, re, sys
   d = json.load(sys.stdin); g = ("gitea_pat", "gitea_repo_pat", "gitea_package_pat")
   print({k: (len(v) if k in g else hashlib.sha256(str(v).encode()).hexdigest()[:12]) for k, v in d.items()})
   sys.exit(0 if all(re.fullmatch(r"[0-9a-f]{40}", str(d.get(f, ""))) for f in g) else 1)'
   git diff --stat      # devworker-seeds.sops.yaml only; every changed value line is ENC[...]
   ```

7. **Ship it in a reviewed PR, then run the Job.** A seed-only merge does NOT re-run the provision
   Job: a completed Job is recreated only when `ttlSecondsAfterFinished` (24 h) reaps it, or when you
   delete it and Flux recreates it. So after the merge:

   ```bash
   $K -n openbao delete job openbao-devworker-provision
   flux --context admin@ai reconcile kustomization openbao -n flux-system
   $K -n openbao logs job/openbao-devworker-provision | tail -1    # devworker provision complete
   ```

   The Job patches `af/dev-workers/dev-worker-N` seed-wins and keeps the sync-owned fields.

8. **Verify every token before any consumer uses it**, on the slot, through its own AppRole (`cred`).
   First, that the vault now serves the NEW values: `GET /user` cannot tell an old token of the same
   account from a new one, so compare SHA-256 prefixes with the ones step 4 printed (prefixes only, never
   values). Once the slot is cut over, the `gitea_pat` rendered into `~/.git-credentials` must match too
   (before cut-over that file carries the shared token); restart `openbao-agent` if it has not re-rendered.

   ```bash
   for f in gitea_pat gitea_repo_pat gitea_package_pat; do
     printf '%s %s\n' $f "$(cred get "$(hostname -s)" $f | tr -d '\n' | sha256sum | cut -c1-12)"; done
   sed -n 's#^https://[^:/@]*:\([^@]*\)@git\.chifor\.me$#\1#p' ~/.git-credentials | tr -d '\n' | sha256sum | cut -c1-12
   ```

   Then the identity. A repository read alone cannot tell a slot token from the shared one; `GET /user` can.

   ```bash
   for f in gitea_pat gitea_repo_pat gitea_package_pat; do printf '%s ' $f
     cred exec "$(hostname -s)" $f T -- sh -c 'printf "Authorization: token %s\n" "$T" \
       | curl -q -s -H @- https://git.chifor.me/api/v1/user' \
       | python3 -c 'import sys,json; u=json.load(sys.stdin); print(u["login"], u["id"], "is_admin=%s" % u["is_admin"])'
   done   # every line: dev-worker-N-bot <its id> is_admin=False
   ```

   Then one in-scope call answers 200 and one out-of-scope call answers 403 per token: `gitea_pat` reads
   `/repos/cchifor/ailab` but not `/packages/cchifor`; `gitea_package_pat` reads `/packages/cchifor` but not
   `/orgs/cchifor/teams`; `gitea_repo_pat` reads `/orgs/cchifor` but not `/packages/cchifor`. Then the
   AppRole isolation, server side (the `cred` unit test stubs `bao` and cannot prove it): the slot reads its
   own three fields, `cred get dev-worker-<M> gitea_pat` for a sibling slot is denied, and a write to its
   own document with the agent's token (`bao kv patch -mount=af dev-workers/<host> probe=1`) answers 403.

**Consumers that key on the login (state on 2026-10-11).** A new slot account must reach each of them
before its slot is cut over:
- **Legacy reviewbot:** `pr_reviewer_merge_authors` names the four slot bots (merge eligibility keys on the
  PR author); it takes effect when both reviewer hosts are converged. There a `merge_authors_by_repo`
  entry ADDS to the global list.
- **platform `OWNER_ACK_USERS`:** a repository variable, changed outside this repository (plan D3).
- **Stateless reviewer (`cchifor/reviewer`): not deployed.** No coordination repository exists
  (`cchifor/reviewer-coord` and `cchifor/reviewbot-coord` both answer 404), so there is no live
  `policy.json` to update. Its deployment must name the four slot bots in `merge_authors` AND in every
  `merge_authors_by_repo` override, because there an override REPLACES the global list for its repository,
  with a transition test in that repository (`dev-worker-bot` and every slot bot eligible, an unrelated
  author denied, per override).

**Rotation, per slot (same machine).** Mint-before-revoke, one slot at a time, never touching `common`
or a sibling:
1. RECORD the tokens being replaced, before anything is minted: their ids and names are the only ones
   step 4 may delete. Expect exactly the three current ones (git, repo, pkg).

   ```bash
   OLD_IDS=$(printf '%s\n' "select string_agg(id::text, ',' order by id) from access_token where uid=$UIDQ;" | sql)
   printf '%s\n' "select id, name from access_token where id in ($OLD_IDS);" | sql      # record this
   ```

2. mint `dw<N>-<kind>-<new operation id>` (enrolment step 4, which records `MINTED`/`MINTED_IDS` and
   the prefixes), seed them (steps 5–6), merge, and run the Job (step 7) — the merge alone changes nothing;
3. on the slot, the `cred get` prefixes, and once cut over the `~/.git-credentials` prefix, must equal
   the minted ones (step 8). Until both match, the slot still uses the old tokens: do not revoke;
4. only then delete exactly the recorded old ids, and read the account's token names back: only the
   three recorded new names may remain. Gitea re-reads a token's row on every use, so a deleted token
   fails at once.

   ```bash
   printf '%s\n' "delete from access_token where uid=$UIDQ and id in ($OLD_IDS);" | sql
   printf '%s\n' "select id, name from access_token where uid=$UIDQ order by id;" | sql   # = MINTED only
   ```

**Re-slot (a different VM takes the slot).** The account name stays; the tokens and the vault access do
not. Rotation's publish-first order would let the previous holder read the replacement tokens,
destroying its AppRole SecretIDs does not revoke the periodic, renewable tokens it already holds, and
the previous holder's cached `~/.git-credentials` keeps working for as long as its PATs exist. The
replacement is held until the end anyway, so the old PATs go at once. In this order, and stop at the
first step that fails:
1. **Hold the replacement's workloads**: no agent sessions, no `claude-job` units, no AgentForge work.
2. **Cut the previous holder out, vault and forge, before the replacement has any SecretID.**
   - **Vault:** `scripts/openbao-revoke-slot-holder.sh dev-worker-N` (`BAO_ADDR` etc. as in
     `openbao-dev-workers.md` § (e)) destroys EVERY SecretID of the role and revokes EVERY token it
     issued, the two sweeps the provision Job's `RETIRED_SLOTS` step runs. It checks every list, lookup,
     destroy and revoke: only an empty `{}`/"No value found" listing or an "invalid accessor" (a token
     that expired meanwhile) count as nothing to do, and anything else (a denial, a sealed or unreachable
     vault, unparsable output) exits 1. **Stop on any non-zero exit.** Prove it: run it again and expect
     `0 secret-id accessors destroyed, 0 tokens revoked`; if the old VM is still up, `cred list` there
     must fail. A run during an OpenBao outage proves nothing; repeat it when the vault is healthy.
     (This is how the 2026-09-23 re-slot of slot 3 was done: the previous holder's SecretIDs destroyed
     and its tokens revoked, then the new machine's SecretID minted.)
   - **Forge, straight after:** record `OLD_IDS` (rotation step 1), delete exactly those ids (rotation
     step 4's delete), and read the account's tokens back: none may remain. Gitea re-reads a token's row
     on every use, so a deleted PAT fails at once; if the old VM is still up, its cached
     `~/.git-credentials` must now answer 401 on `GET /user`. The slot has no working Gitea token until
     step 4, which is fine: nothing runs on it.
3. **Only then mint the replacement's SecretID** (`openbao-dev-workers.md` § (e), for this one host),
   store it in SOPS and converge the replacement (§ (f)); its bao agent logs in, its workloads stay held.
4. **Mint, publish and verify the new PATs**: enrolment steps 4–8 above with a new operation id,
   including the fingerprint comparison of rotation step 3. Enrolment step 8's AppRole checks run on the
   replacement, whose SecretID exists since step 3. The account's tokens must then be exactly the three
   recorded new names.
5. **Only then release the replacement's workloads.**

A **retired** slot's account is disabled (tokens deleted first, then `prohibit_login`), never deleted, and
its login leaves `dev_worker_gitea_users` (`ansible/group_vars/dev_workers.yml`;
`scripts/check-slot-enumerations.py` enforces it).

## Phase 0: the owner gate on platform `main` (INSTALLED 2026-10-06)

### Record

Installed on `cchifor/platform` `main` on 2026-10-06 (Gitea 1.26.1), after the authority guard PR
(`.github/workflows/s2s-authority-guard.yml` plus `scripts/ci/check-s2s-authority.py`) merged.

- **Protected patterns: 26.** The 23 patterns of the plan (brace-expanded) plus
  `docs/decisions/ADR-034-s2s-projected-token-identities.md`, `scripts/ci/install-uv.sh` and
  `scripts/ci/with-retry.sh`. The list is below.
- **Status contexts:** `S2S Authority Guard / guard*` added; the 4 existing contexts kept.
- **Push:** whitelist `chifor` and `gitea_admin`.
- **Admin override:** `block_admin_merge_override: false` (the owner path).
- **Rule JSON:** saved at
  `home/ailab/kubernetes/infra/_out/platform-main-protection-before-20261006.json` and
  `platform-main-protection-after-20261006.json` (same directory, gitignored).

Gitea matches with gobwas/glob, `.` and `/` as separators, and brace support is unverified, so every
brace is EXPANDED into separate patterns. The API field is one `;`-separated string; the list, one
pattern per line:

```
deploy/helm/values/providers/ailab-s2s-registry.yaml
deploy/gitops/flux/clusters/ailab/**
deploy/helm/charts/gatekeeper/**
deploy/helm/templates/_helpers.tpl
infra/gatekeeper/src/app/gatekeeper/service_registry.py
infra/gatekeeper/src/app/gatekeeper/service_verifier.py
infra/gatekeeper/src/app/gatekeeper/service_token.py
infra/gatekeeper/src/app/gatekeeper/tokenreview_verifier.py
infra/gatekeeper/src/app/gatekeeper/config.py
infra/gatekeeper/src/app/core/lifecycle.py
infra/gatekeeper/src/app/core/config/**
infra/gatekeeper/src/app/main.py
infra/gatekeeper/src/app/__main__.py
infra/gatekeeper/src/app/cli/**
infra/gatekeeper/Dockerfile
infra/gatekeeper/pyproject.toml
infra/gatekeeper/uv.lock
.github/workflows/s2s-authority-guard.yml
scripts/ci/check-s2s-authority.py
scripts/ci/test_check_s2s_authority.py
scripts/ci/check-ailab-pins.py
scripts/ci/list-ailab-pins.py
deploy/secrets/ailab/**
docs/decisions/ADR-034-s2s-projected-token-identities.md
scripts/ci/install-uv.sh
scripts/ci/with-retry.sh
```

Beyond the plan: `deploy/gitops/flux/clusters/ailab/**` (a single listed Flux file could otherwise be
sidestepped by another file in that directory carrying arbitrary kinds) and
`deploy/secrets/ailab/**` (a plaintext Secret there could shadow the SOPS `gatekeeper-secrets`).
Expect about 19 owner reviews a month.

### Re-apply procedure

Use it to restore or extend the rule. If its first lines print `not an ailab checkout` or `STOP`,
nothing after them may run: `cd` into an ailab checkout and start again. It needs a **repo-admin** token for `cchifor/platform` (the
owner's, held outside the workers). Gitea applies only the FIRST matching rule, so patch the
effective one. The PATCH MERGES with the live rule: it unions the live `protected_file_patterns` and
`status_check_contexts` with the documented ones and never replaces them.

```sh
G=https://git.chifor.me/api/v1/repos/cchifor/platform
# Snapshots and the pattern list live in the MAIN checkout's gitignored kubernetes/infra/_out/ (a git
# worktree has no _out/), never in the current directory. Run this from inside any AILAB checkout:
# from a platform checkout the same path would not be gitignored, so refuse anything else.
case "$(git remote get-url origin 2>/dev/null)" in
  *cchifor/ailab*) OUT="$(cd "$(git rev-parse --git-common-dir)/.." && pwd -P)/kubernetes/infra/_out" ;;
  *) echo "not an ailab checkout: cd into one first" >&2; OUT= ;;
esac
[ -n "$OUT" ] && git -C "${OUT%/kubernetes/infra/_out}" check-ignore -q kubernetes/infra/_out/x \
  && mkdir -p "$OUT" || { echo "STOP: _out/ is not a gitignored ailab path; do not run the rest" >&2; OUT=; }
# Every later use of OUT goes through ${OUT:?}: with OUT cleared above, each command aborts instead of
# writing to /, and the PATCH is skipped because BODY stays empty.
B="${OUT:?refused: not a gitignored ailab checkout}/main-protection-before.json"
curl -s -H "Authorization: token $OWNER_TOKEN" $G/branch_protections            # find the effective rule for main
RULE=<rule_name of the effective rule from the output above>   # often `main`, but use what the output shows
curl -s -H "Authorization: token $OWNER_TOKEN" $G/branch_protections/$RULE > "${B:?refused}"
cat > "${OUT:?refused: not a gitignored ailab checkout}/patterns.txt" <<'EOF'
deploy/helm/values/providers/ailab-s2s-registry.yaml
deploy/gitops/flux/clusters/ailab/**
deploy/helm/charts/gatekeeper/**
deploy/helm/templates/_helpers.tpl
infra/gatekeeper/src/app/gatekeeper/service_registry.py
infra/gatekeeper/src/app/gatekeeper/service_verifier.py
infra/gatekeeper/src/app/gatekeeper/service_token.py
infra/gatekeeper/src/app/gatekeeper/tokenreview_verifier.py
infra/gatekeeper/src/app/gatekeeper/config.py
infra/gatekeeper/src/app/core/lifecycle.py
infra/gatekeeper/src/app/core/config/**
infra/gatekeeper/src/app/main.py
infra/gatekeeper/src/app/__main__.py
infra/gatekeeper/src/app/cli/**
infra/gatekeeper/Dockerfile
infra/gatekeeper/pyproject.toml
infra/gatekeeper/uv.lock
.github/workflows/s2s-authority-guard.yml
scripts/ci/check-s2s-authority.py
scripts/ci/test_check_s2s_authority.py
scripts/ci/check-ailab-pins.py
scripts/ci/list-ailab-pins.py
deploy/secrets/ailab/**
docs/decisions/ADR-034-s2s-projected-token-identities.md
scripts/ci/install-uv.sh
scripts/ci/with-retry.sh
EOF
PY=python3   # python3 on Linux hosts; use PY=python in Git Bash
BODY=$($PY - "${OUT:?refused}/patterns.txt" "${B:?refused}" <<'PYEOF'
import json, sys
want = [l.strip() for l in open(sys.argv[1], encoding='utf-8') if l.strip()]
live = json.load(open(sys.argv[2], encoding='utf-8'))
pats = [p for p in (live.get('protected_file_patterns') or '').split(';') if p]
for p in want:
    if p not in pats:
        pats.append(p)
ctx = list(live.get('status_check_contexts') or [])
if 'S2S Authority Guard / guard*' not in ctx:
    ctx.append('S2S Authority Guard / guard*')
print(json.dumps({'protected_file_patterns': ';'.join(pats),
                  'enable_status_check': True,
                  'status_check_contexts': ctx}))
PYEOF
)
[ -n "$BODY" ] && curl -s -X PATCH -H "Authorization: token $OWNER_TOKEN" -H "Content-Type: application/json" \
  $G/branch_protections/$RULE -d "$BODY"
```

Re-read the rule and diff it against `$B` (`main-protection-before.json` in the same `_out/`; only those
two fields may change).

### Rule after the change (2026-10-06, non-secret fields only)

```json
{
  "protected_file_patterns": "deploy/helm/values/providers/ailab-s2s-registry.yaml;deploy/gitops/flux/clusters/ailab/**;deploy/helm/charts/gatekeeper/**;deploy/helm/templates/_helpers.tpl;infra/gatekeeper/src/app/gatekeeper/service_registry.py;infra/gatekeeper/src/app/gatekeeper/service_verifier.py;infra/gatekeeper/src/app/gatekeeper/service_token.py;infra/gatekeeper/src/app/gatekeeper/tokenreview_verifier.py;infra/gatekeeper/src/app/gatekeeper/config.py;infra/gatekeeper/src/app/core/lifecycle.py;infra/gatekeeper/src/app/core/config/**;infra/gatekeeper/src/app/main.py;infra/gatekeeper/src/app/__main__.py;infra/gatekeeper/src/app/cli/**;infra/gatekeeper/Dockerfile;infra/gatekeeper/pyproject.toml;infra/gatekeeper/uv.lock;.github/workflows/s2s-authority-guard.yml;scripts/ci/check-s2s-authority.py;scripts/ci/test_check_s2s_authority.py;scripts/ci/check-ailab-pins.py;scripts/ci/list-ailab-pins.py;deploy/secrets/ailab/**;docs/decisions/ADR-034-s2s-projected-token-identities.md;scripts/ci/install-uv.sh;scripts/ci/with-retry.sh",
  "status_check_contexts": [
    "CI / ci-gate*",
    "E2E Preflight / preflight*",
    "E2E Tests / smoke*",
    "Contract Tests / contract-gate*",
    "S2S Authority Guard / guard*"
  ],
  "enable_push": true,
  "push_whitelist_usernames": [
    "chifor",
    "gitea_admin"
  ],
  "required_approvals": 1,
  "block_admin_merge_override": false,
  "enable_status_check": true
}
```

### Gate tests (Phase 0 step 5): results

Gitea 1.26 checks merge preconditions in this order: status checks, approvals, rejected reviews,
official review requests, outdated branch, protected files. A merge attempt alone therefore cannot
isolate the protected-files check, so protected-file detection is read from the DB instead.

1. **Pattern detection.** PRs #2095, #2096 and #2097, authored by `dev-worker-bot` with label
   `no-automerge`, together touched one file per original pattern plus the unprotected control
   `infra/gatekeeper/src/app/gatekeeper/routes.py`. All 23 original patterns were flagged in
   `pull_request.changed_protected_files`, and the control never was. Gitea records at most 10 files
   per PR, hence 3 PRs.
2. **Bot merge routes.** Merge, squash, rebase and `force_merge` by the bot all returned 405. Status
   checks are Gitea's first precondition, so this proves the gate holds but not which check fired
   (hence item 1).
3. **Direct push.** A direct push to `main` by `dev-worker-bot` was rejected ("branch main is
   protected from changing file ...").
4. **Same permission class.** The reviewer bots that actually merge (`reviewer-codex`,
   `reviewer-claude`) have the same permission class as `dev-worker-bot` (write, non-admin; verified
   with the collaborator-permission API).
5. **End-to-end refusal on a green, bot-approved PR (#2098, 2026-10-06).** CI green with the guard success, 2 approvals (reviewer-codex, reviewer-claude); dev-worker-bot merge via merge, squash, rebase and force_merge -> HTTP 405 "Changed protected files". The PR was closed unmerged.
   **Added patterns (#2099):** the PR flagged the 3 added patterns (ADR-034, `install-uv.sh`,
   `with-retry.sh`) and not the control. All 26 patterns are now proven.
6. Controls still to record: the **owner path** (an admin merge of the Phase 2a/3 PRs) and the
   **unrelated-PR control** (the next non-protected merge goes through the existing automation).
7. A red guard (a forbidden setting, e.g. `gatekeeper.serviceAuth.composite.enabled: true` in
   `ailab.yaml`) blocks the merge, and the guard check is reported on that PR.

If the patterns do not hold, apply the plan's Phase 0 step 7 fallback (`required_approvals >= 1` on
the effective `main` rule, keeping existing protections) and repeat. Do NOT proceed untested.

### Recording the results

Write a dated record in the S2S ADR (the plan's Phase 0 step 6): the Gitea version
(`curl -s https://git.chifor.me/api/v1/version`), the rule JSON after the change, a table of
pattern x route -> blocked/allowed, and the red-guard, unrelated-PR and owner-path outcomes. Author
or confirm it through a non-shared identity (next section).

## D2 and D3: owner acceptance records

The owner decided D2 and D3 directly in the session on 2026-10-06, outside the shared login (the
ADR records them; see "How to record" below). The decisions:

- **D2: ACCEPTED (2026-10-06), together with the stale-token revocation below.** Residual bypasses that stay bot-approvable after Phase 0: unprotected gatekeeper modules
  (`routes.py`, `helpers.py`, the rest of `infra/gatekeeper/**`), `ailab.yaml` digest pins and `ci.yml`,
  `build.yml` (including `/release-build`), `scripts/ci/reviewed-release-build.py`,
  `protect-ailab-images.yml`, provenance of `ailab`-family tags, and the ailab Flux cluster-admin
  path into `strive-ailab`.

  **Platform-side Flux residual:** platform Flux Kustomizations without `serviceAccountName` and
  cluster-admin controllers apply whatever a bot-approvable path puts in the tree, and
  `deploy/components/**` is such a route (not a protected pattern).

  **Further residuals found at execution (2026-10-06), migrated the same day.** Automation that
  held `chifor` (site-admin) tokens was an owner-gate bypass path; none of it needed site-admin:
  - `ci-rerun-watchdog`, `cloud-power` and the reviewer webhook check now use `org-ops-bot`. It is a
    NON-admin member of the org Owners team (team 1), holding three tokens:
    - `org-ops-watchdog-20261006` with read:organization,read:repository. The watchdog is still in
      DRY_RUN; its rerun POST will need a separate non-owner write token.
    - `org-ops-cloud-power-20261006` with write:organization.
    - `org-ops-hookcheck-20261006` with read:organization.
  - `forge-actions-release` is replaced by `release-bot`. It sits in team `release` (code and
    releases read, packages write, `cchifor/forge` only), with token `forge-release-20261006`. It is
    the forge repo secret `FORGE_RELEASE_TOKEN` plus variable `FORGE_RELEASE_USERNAME`.
  - Revoked: `agentforge-ui` (scope `all`, held in AgentForge's `gitea_credentials` table and used
    only by its project wizard, so reconnect a scoped token in the UI if that is needed), and the
    dead session tokens `cloud-power-drain-pr` and `cloud-ci-session-20260923`. The replaced
    `ci-rerun-watchdog`, `cloud-power-drain`, `reviewbot-hook-check` and `forge-actions-release`
    are revoked once their replacements are proven in use.
  - 20 stale `chifor` tokens unused for 14+ days were revoked earlier (ids 9 25 30 31 76 77 84 85 87
    100 160 161 162 163 176 178 179 180 189 202, including `cp-all` with scope `all`).

  **Still open (owner credentials and accepted residuals):**
  - `cc-admin-20260913` is the owner's workstation credential (`~/.git-credentials` and Windows
    Credential Manager, `chifor@git.chifor.me`). It is interactive, not automation.
  - The org account `cchifor` (a converted user, uid 2) still owns 21 tokens. One of them is this
    workstation's default `git.chifor.me` credential, and it likely acts with owner rights on every
    org repo. Migrating those tokens is the owner's call.
  - `org-ops-bot` is an org owner. write:organization (cloud-power's runner pause, for which Gitea
    has no narrower scope) can also manage team membership. That token lives only in the
    cloud-power api pod, whose ingress is oauth2-proxy-only.
  - One read-only token on the site-admin `gitea_admin` is held by automation: `flux-ailab-read`
    (read:repository, `flux-system/flux-gitea-auth`). The second, `af-ci-scaler-2941` (read:admin),
    was deleted with AgentForge on 2026-10-31 (ADR 0041), along with every token of the twelve
    AgentForge bot accounts.
  - The operator's temporary `phase0-setup-20261006` is deleted after the Phase 3 owner merge.

- **D3: RESTRICT PRE-FLIP (decided 2026-10-06).** Gatekeeper supports a per-audience `grant_types`
  list. `svc-harness` gets `svc-mcp: [client_credentials, token_exchange]` and `[token_exchange]`
  for `svc-integration`, `svc-airlock`, `svc-workflow`, `svc-knowledge`, `svc-profile`,
  `svc-notification` and `svc-digest`. A harness audit found `client_credentials` used only for the
  `svc-mcp` capability publish; delegation issue and redeem require `token_exchange`. The plain-HTTP
  replay window on the harness-to-gatekeeper hop remains a follow-up.
  **Identity boundary:** any pod in `strive-ailab` that runs as ServiceAccount `harness` with a
  projected token for audience `strive-gatekeeper` holds the svc-harness identity.
  **Amended 2026-12-21** (platform ADR-034's amendment, the owner's decision of 2026-12-14):
  `svc-harness` also gets `svc-tms: [client_credentials]` with exactly
  `tms:live-run-eligibility:read`, never as a delegated audience, live since 2026-12-16. The
  probe's `d3-policy` check expects both client-credentials audiences.

**D2/D3 acceptance must be recorded BEFORE Phase 3.** Done 2026-10-06: both were decided directly by the owner (D2 accepted; D3 restrict pre-flip) and are recorded in platform `docs/decisions/ADR-034-s2s-projected-token-identities.md` (owner-protected).

**How to record, through a non-shared channel.** The acceptance must not be authored from the shared
`chifor` login that workers could have used. Either (a) commit or approve the ADR text as a distinct
non-shared owner identity (own device, own credentials, present on no worker), or (b) give a direct
confirmation outside the shared login (for example a signed commit, or a message to the reviewers
over a separate channel) and reference it in the ADR. Anything authored through `dev-worker-bot` or a
worker's credentials does not count.

## Phase 4: activation checks

Run these after the flip (#2092) lands. The owner runs them from a machine that is not a dev worker, with
the `admin@ai` context. Every gatekeeper check runs against each replica on its own: the script
execs into container `gatekeeper` of each pod and drives `http://127.0.0.1:5000` with the pod's
own python. The gatekeeper NetworkPolicy admits only Traefik and the `allowedClients`, so a
request to a pod IP from anywhere else would test the NetworkPolicy, not gatekeeper.

**Pre-flip / roll acceptance, per replica:**

- The effective `extras_sha` equals the rendered hash. `extras_sha` is the SHA-256 of the exact
  ConfigMap data bytes:
  `kubectl -n strive-gatekeeper get cm gatekeeper-registry-extras -o jsonpath='{.data.registry\.yaml}' | sha256sum`.
  It is NOT the pod annotation `checksum/registry-extras`, which hashes the whole rendered template.
- `gatekeeper_service_registry_extras_rejected == 0`, and every
  `gatekeeper_service_registry_extras_refused_total{reason}` series is 0.
- The `base_sha` values agree.
- A preshared mint succeeds (Service plus both pods' `service_token_minted` logs).
- The e2e lane passes.
- `report-ailab-pin-drift` shows 0 torn.

Before the flip, check the first three by hand. The probes script below cannot run yet: it mints
the harness's token, and a dark harness has no ServiceAccount.

```sh
G="kubectl --context admin@ai -n strive-gatekeeper"
$G get cm gatekeeper-registry-extras -o jsonpath='{.data.registry\.yaml}' | sha256sum
for p in $($G get pod -l app.kubernetes.io/name=gatekeeper -o name); do
  echo "$p"
  $G exec "$p" -c gatekeeper -- python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:5000/metrics',timeout=5).read().decode())" \
    | grep -E '^gatekeeper_service_registry_(info|extras_rejected|extras_refused_total)'
done
```

After the flip, and on every later roll, the probes script checks the same three items per replica
from the pod's own `/metrics`: its `registry` check and its "Registry agreement" section. The last
three items stay manual.

### The probes: `scripts/s2s/phase4-probes.sh` (mandatory after the flip)

```sh
scripts/s2s/phase4-probes.sh --dry-run   # the plan; no cluster or network call
scripts/s2s/phase4-probes.sh             # exit 0 required; anything else: darken (below)
```

**Tokens.** The script makes three TokenRequests (`kubectl create token`, 10 minutes, no stored
object):

- SA `harness` for audience `strive-gatekeeper`;
- SA `harness` for `not-strive-gatekeeper`;
- SA `default` for `strive-gatekeeper`.

They stay in shell variables and reach the pod on stdin only. The script never prints a token, and
it decodes a minted JWT only for the claims it asserts. Gatekeeper logs each probe mint as
`service_token_minted grant=client_credentials client_id=svc-harness target=svc-mcp tenant=00000000-0000-0000-0000-000000000001` (the operator tenant: Gatekeeper's tenant allowlist refuses any other tenant for `svc-harness`, which has no `tenants` and no pin).

**Per replica.** The program is `scripts/s2s/phase4_probe.py`; its expectations cite gatekeeper at
platform `ac123f047` line by line. Every request has the harness's own `client_credentials` shape
(`s2s.ts:297-301,346-348`): the Bearer, and no `client_secret`.

| Check | Request | Expected |
|---|---|---|
| `registry` | `GET /metrics` | The loaded `extras_sha` equals the mounted file; `extras_rejected` is 0; every `extras_refused_total` is 0. |
| `d3-policy` | the mounted extras | `client_credentials` is open for `svc-mcp` and `svc-tms` only; `svc-tms` carries exactly `tms:live-run-eligibility:read`, grant types `[client_credentials]`, and is not in `may_act_for_audiences`; `k8s_subject` is `system:serviceaccount:strive-ailab:harness`. |
| `k8s-mint[svc-mcp]` | harness token as `svc-harness`, audience `svc-mcp`, the operator tenant `00000000-…-0001` | 200, with: `sub` = `azp` = `svc-harness`; `platform_target_service` = `svc-mcp`; the tenant claim; no `act`; `exp - iat` ≤ 300; the scopes the registry grants. The replica must also count a positive-cache miss and an `authenticated` TokenReview, which proves a fresh review on THAT replica. |
| `d3-refused[<aud>]` | the same request, for each token_exchange-only audience | 403 `unauthorized_client`, `client 'svc-harness' not allowed grant 'client_credentials' for audience '<aud>'`. |
| `refuse-preshared[svc-deepagent]` | harness Bearer, no secret | 401 (no fallback). |
| `refuse-unregistered[svc-phase4-unregistered]` | harness Bearer, an unregistered client_id | 401. |
| `refuse-second-k8s[<id>]` | harness Bearer, another k8s entry (only when the extras have one) | 401 (the `sub` precheck). |
| `refuse-other-sa` | the `default` SA's token as `svc-harness` | 401 (the `sub` precheck). |
| `refuse-wrong-audience` | the harness SA's token for the wrong audience | 401 (the `aud` precheck). |
| `refuse-no-token` | no Authorization header | 401. |
| `refusals-identical` | | Every refusal has the same body: `{"error":"invalid_client","error_description":"invalid client credentials"}`. |

**Across replicas.** Each loaded `extras_sha` equals the sha256 of ConfigMap
`gatekeeper-registry-extras` `data.registry.yaml`, and `base_sha` is the same on every replica.

**#2092's checks that the script runs:**

- HelmRelease `strive` is Ready.
- Exactly one harness pod, Running and Ready, as SA `harness`.
- Its init container `migrate` is Completed (exit 0).
- `HARNESS_CLIENT_TOKEN_FILE` is set, and no `HARNESS_CLIENT_SECRET` is.
- SA and IngressRoute `harness` are present.
- An unauthenticated `GET https://strive.place/api/harness/admin/v1/chat` answers 401, not a login
  302.

**The second k8s entry.** The plan's refusal "a second k8s entry claimed with the harness token"
needs a second `auth_method: k8s` entry, and today `svc-harness` is the only one. Two checks stand
in for it:

- `refuse-unregistered`: the harness token cannot claim an identity outside the registry.
- `refuse-other-sa`: another ServiceAccount's valid `strive-gatekeeper` token cannot claim
  `svc-harness`. This is the same `sub` precheck (`tokenreview_verifier.py:177-178`), from the
  other side.

When the extras gain a second k8s entry, `refuse-second-k8s` runs as well, automatically.

**Still manual (#2092).** The script prints a reminder for both:

- The `@api` assistant journeys (`tests/e2e/journeys/assistant/api-*.spec.ts`) pass live against
  `https://strive.place` with the persona, one worker.
- `report-ailab-pin-drift` shows 0 torn. From a platform checkout at main:
  `uv run --quiet python3 scripts/ci/report-ailab-pin-drift.py --count-app-templates --fail-on-torn --fail-on-incoherent`.

**On any failure, darken the harness.** The script prints `DARKEN THE HARNESS` and these commands.
First the freeze, top-down: the root Kustomization, then `platform`, then `platform-app`, then the
HelmRelease, then the scale:

```sh
kubectl --context admin@ai -n flux-system patch kustomization flux-system --type=merge -p '{"spec":{"suspend":true}}'
kubectl --context admin@ai -n flux-system patch kustomization platform --type=merge -p '{"spec":{"suspend":true}}'
kubectl --context admin@ai -n flux-system patch kustomization platform-app --type=merge -p '{"spec":{"suspend":true}}'
kubectl --context admin@ai -n strive-ailab patch helmrelease strive --type=merge -p '{"spec":{"suspend":true}}'
kubectl --context admin@ai -n strive-ailab scale deployment/harness --replicas=0
```

Make it durable with a platform PR setting `harness.enabled: false` in
`deploy/helm/values/providers/ailab.yaml` (revert #2092). **Only after that PR has merged**, resume.
This is a separate block, so pasting the freeze never un-freezes.

Resume with `scripts/s2s/flux-resume.sh`, never by hand (see "Resuming the release" below):

```sh
scripts/s2s/flux-resume.sh --after-revert   # optional: --sha <the revert's merge commit on platform main>
```

- **Freeze top-down, the Kustomizations before the HelmRelease.** Each parent re-applies its
  children from git and drops a `kubectl patch` suspend: the root `flux-system/flux-system`
  applies `platform`, and `platform` applies `platform-app` (and `platform-secrets`). A freeze of
  `platform-app` and the HelmRelease alone was undone twice within minutes on 2026-10-08 (incident
  AG2-1). The Flux Kustomization `flux-system/platform-app` (path
  `deploy/gitops/flux/clusters/ailab/app`) re-applies the HelmRelease from git. It clears a
  hand-set HelmRelease suspend within one reconcile: observed 2026-10-06, suspended at 17:21Z and
  cleared at 17:22:39Z. The HelmRelease suspend is still needed: the HelmRelease uses
  `reconcileStrategy: Revision`, so every platform commit upgrades the release, and Helm's
  three-way merge puts `replicas: 1` back.
- **What freezing costs.** With the root suspended, every ailab GitOps change waits, as do every
  strive-ailab deploy and everything else that `platform` and `platform-app` apply, until
  `flux-resume.sh` resumes them.
- **Resuming the release** is `scripts/s2s/flux-resume.sh`, never a hand-typed un-suspend. Waiting
  on the Kustomization's `observedGeneration` proves nothing: it also moves when suspend is toggled.
  If the source still serves the pre-merge artifact, an un-suspended Kustomization re-applies the old
  HelmRelease and clears its suspend. The script stops (exit 1) at the first gate that does not pass
  within `PHASE4_RESUME_TIMEOUT_SECONDS` (default 600), and touches nothing after it. Its gates:
  1. **The target.** `--sha`, else platform main now
     (`git ls-remote https://git.chifor.me/cchifor/platform.git refs/heads/main`).
  2. **The source.** It requests a reconcile of GitRepository `flux-system/platform`
     (`reconcile.fluxcd.io/requestedAt`), then waits until `.status.artifact.revision` is
     `main@sha1:<target>`. Without `--sha` a later main also counts: main is append-only, so it
     descends from the target. Nothing is resumed before this.
  3. **The Secrets.** If Kustomization `platform-secrets` is suspended (drill 2 freezes it), it
     un-suspends it first. It then waits until the Kustomization has processed the new generation,
     `.status.lastAppliedRevision` is `main@sha1:<target>` and Ready is True. With `--after-config`
     it requires this even when `platform-secrets` was not suspended, because values that land
     before the Secret would point the ten services at preshared secrets the registry does not hold
     yet. Otherwise an unsuspended `platform-secrets` is not a gate: a darken must not depend on it.
  4. **The Kustomization.** It un-suspends `platform-app`, then waits until
     `.status.lastAppliedRevision` is `main@sha1:<target>` and Ready is True.
  5. **The HelmRelease.** It un-suspends it only if `.spec.suspend` still reads true (the
     Kustomization's re-apply normally clears it). Then it waits until Ready is True and
     `.status.history[0].chartVersion` carries the target's first 12 hex.
  6. **The end state.** With `--after-revert`, `deployment/harness` must be gone. With
     `--after-drill`, it scales the harness to 1 and waits for the rollout. With `--after-config`
     (a config-only rollback or re-forward that keeps the harness, drill 2), `deployment/harness`
     must still exist with its rollout complete.
  7. **The parents.** It resumes `platform`, then the root `flux-system`, each only if suspended,
     and waits until the Kustomization's `observedGeneration` reaches the generation the
     un-suspend created, its `lastAppliedRevision` equals what its own source serves, and Ready
     is True. `lastHandledReconcileAt` is not used: the root applies its own object from git and
     drops the `requestedAt` annotation (drill 2, 2026-10-08).

  `--dry-run` prints these exact commands without any call.
- **Deleting the harness pod does not revoke.** The Deployment is `Recreate` and brings up a fresh,
  valid identity.
- **Scaling to 0 does.** The projected token is bound to the pod; drill 4 measures how fast.

**Every later roll of an active registry** repeats the pre-flip acceptance and the per-replica
probes: the in-cluster Job below (a PR bumps its revision), or
`scripts/s2s/phase4-probes.sh --gatekeeper-only` from a workstation.

### In-cluster Job: `s2s-phase4-probe`

The per-replica half of the probes (`--gatekeeper-only`), run by a Job in `strive-ailab` instead of
by `kubectl exec` from a workstation. A dev worker reads the verdict without exec, secrets or a
token of its own. Manifests: `kubernetes/apps/infrastructure/s2s-phase4-probe/`, applied by the
Flux Kustomization `s2s-phase4-probe` (`wait: false`: a failed probe never gates a layer). Program:
`scripts/s2s/phase4_job.py`, which runs `scripts/s2s/phase4_probe.py` for each replica. Both are
copied byte for byte into the manifest directory; a test fails on drift.

**What it does.**

1. Reads `endpoints/gatekeeper` in gatekeeper's namespace. Any not-ready address (a roll in
   flight), or fewer than 2 ready replicas, fails the run before a token exists.
2. Reads ConfigMap `gatekeeper-registry-extras` through the API, from gatekeeper's namespace, and
   writes its `data.registry.yaml` byte for byte to an emptyDir. A pod cannot mount another
   namespace's ConfigMap, and gatekeeper runs in its own namespace, `strive-gatekeeper` (below).
3. Makes the same three TokenRequests as the workstation script (600 s, the API minimum), with
   its own ServiceAccount token. The tokens stay in the process's memory: never argv, env, a file
   or the log.
4. Runs every check of the table above against each replica at its pod IP (`http://<IP>:5000`).
   Using that copy, `registry` compares each replica's loaded
   `extras_sha` with the ConfigMap as it is now. `OWNTOKEN` is not printed: the Job cannot read
   gatekeeper's own token. Drill 3 (rotation) stays on the workstation script.
5. Checks that `base_sha` is the same on every replica, prints a table, and exits 0 only if every
   replica passed (Job `Complete`). Otherwise the Job is `Failed`; `backoffLimit: 0`, so a failure
   is never retried into a pass.

**Access, exactly.** The Job, its ServiceAccount `s2s-phase4-probe` and its pod are in `strive-ailab`.
The ServiceAccount has two Roles:

- Role `s2s-phase4-probe` in `strive-ailab`: `create` on `serviceaccounts/token` with
  `resourceNames: [harness, default]`.
- Role `s2s-phase4-probe-gatekeeper` in gatekeeper's namespace: `get` on `endpoints` with
  `resourceNames: [gatekeeper]`, and `get` on `configmaps` with
  `resourceNames: [gatekeeper-registry-extras]`.

Nothing else: no pods, exec, secrets, list or watch. The probe pod reaches gatekeeper through the
ailab NetworkPolicy `s2s-phase4-probe-to-gatekeeper`, which lives in gatekeeper's namespace. It
selects the gatekeeper pods and admits only pods in namespace `strive-ailab` labelled
`app.kubernetes.io/name: s2s-phase4-probe` + `app.kubernetes.io/component: probe`, on TCP 5000. NetworkPolicies are additive, so the platform chart's `gatekeeper` policy
and its `allowedClients` are unchanged. The pod runs as non-root with a read-only root filesystem,
no privileges and every capability dropped. RBAC cannot narrow a TokenRequest's audience, so
anyone who can run a pod as this ServiceAccount can act as `svc-harness` for 10 minutes. Anyone who
can create pods in `strive-ailab` can already do that by naming `serviceAccountName: harness`.

**Trigger: one Flux-applied Job, no CronJob.** After every gatekeeper roll, a PR bumps
`spec.template.metadata.annotations["probe/revision"]` in `job.yaml` (any new value; the
convention is `<date>.<n>`). A Job's pod template is immutable, so the apply fails as immutable,
and the `kustomize.toolkit.fluxcd.io/force` annotation makes Flux delete and recreate the Job.
That is a new run on the next reconcile (10 min), or at once with
`flux reconcile kustomization s2s-phase4-probe`. A change to either script renames the generated
ConfigMap and re-runs the Job the same way. Why no CronJob: a suspended CronJob would be a second
copy of the pod template to keep in sync, and the PR trigger does not need it. The owner can also
re-run without a PR:

```sh
kubectl --context admin@ai -n strive-ailab delete job s2s-phase4-probe
flux --context admin@ai reconcile kustomization s2s-phase4-probe
```

`ttlSecondsAfterFinished` is 7 days. When it reaps the Job, Flux re-applies it and it runs again,
which gives a weekly re-check of the live fleet at the same revision. During a drill that takes the
harness out of service, a run fails with `FAIL token harness` (the ServiceAccount is gone) or a
refused mint. That is expected; read it, don't act on it.

**Reading it (dev worker, read-only):**

```sh
platform kubectl -n strive-ailab get job s2s-phase4-probe        # COMPLETIONS 1/1 = pass; Failed = fail
platform kubectl -n strive-ailab logs job/s2s-phase4-probe
```

| Log line | Meaning |
|---|---|
| `S2S-PHASE4 namespace=… gatekeeper_namespace=… revision=<r> program_sha256=<h>` | The token namespace, gatekeeper's namespace, the run's revision (from the pod annotation) and the probe program's hash. Check that `<r>` is the one your PR set. |
| `S2S-PHASE4 replicas <pod>=http://<ip>:5000 …` | The ready replicas from `endpoints/gatekeeper`, each probed at its own pod IP. |
| `FAIL endpoints: <pod> is not ready …` / `… N ready gatekeeper replica(s), expected 2` | A roll in flight or a short fleet. Nothing was minted or probed. Re-run after the roll. |
| `S2S-PHASE4 extras configmap=<ns>/gatekeeper-registry-extras sha256=<h>` | The ConfigMap as read now. Every replica's `extras_sha` must equal `<h>`. `INFO configmap … is absent` means there are no extras, and every replica's `registry` check fails. `FAIL extras: … HTTP 403` means the gatekeeper-side Role is missing (for example, the wrong namespace after the move). |
| `PASS token <name> (TokenRequest sa=… audience=… 600s; never printed)` | One of the three TokenRequests succeeded. `FAIL token <name>: … HTTP 403 reason=Forbidden` means the Role or RoleBinding is missing; `HTTP 404 reason=NotFound` for `harness` means the harness ServiceAccount is gone (a dark harness). |
| `== replica <pod> <ip>` | The start of one replica's checks. |
| `  [<pod>] REGISTRY base_sha=… extras_sha=… file_sha=…` | What that replica loaded at boot, and the hash of the ConfigMap mounted in the Job. |
| `  [<pod>] PASS <check> (…)` / `  [<pod>] FAIL <check>: …` | One row of the table above, for that replica. |
| `  [<pod>] INFO …` | Context only, never a verdict (for example: svc-harness is the only k8s entry). |
| `  [<pod>] RESULT pass\|fail` | That replica's own verdict. |
| `PASS registry-agreement (base_sha … on every replica)` | The base registry is the same everywhere. A `FAIL` means the replicas run different base registries. |
| `SUMMARY` and the table | One row per replica: `PASS`, or `FAIL` with the failed check ids. |
| `RESULT pass` / `RESULT fail` (no prefix) | The Job's verdict. It matches the exit code and the Job's `Complete` or `Failed` status. |
| `FAIL internal: unexpected <Type>` | The program hit an unexpected error. By design it prints no traceback, which could carry request material. Re-run it, or fall back to the workstation script. |

A `FAIL` on a replica means the same as it does from the workstation script: **darken the harness**
(the commands above). The worker reports it, and the owner darkens.

**Gatekeeper's namespace (the A.2 move).** Gatekeeper's namespace is set in one place for the Job:
`namespace:` in `kubernetes/apps/infrastructure/s2s-phase4-probe/gatekeeper-ns/kustomization.yaml`.
That one line moves the gatekeeper-side Role, its RoleBinding and the NetworkPolicy. A kustomize
replacement copies the same value into the Job's `GATEKEEPER_NAMESPACE`. The workstation script
has the matching constant `GK_NS` in `scripts/s2s/phase4-probes.sh`, and a test fails while the
two differ. Gatekeeper moved to `strive-gatekeeper` with the platform A.2 cutover, and both lines now
say `strive-gatekeeper`. They changed together, in one ailab PR merged only after the cutover was live
(the namespace existed, `endpoints/gatekeeper` there was 2/2 ready, and the old gatekeeper was gone
from `strive-ailab`). A cutover rollback reverts that PR together with the platform revert, not after
it. The env change recreates the Job, so the probe runs against the current namespace on that
reconcile. The TokenRequest Role, the ServiceAccount, the Job and
the NetworkPolicy's `namespaceSelector` (`strive-ailab`) do not change.

**First run.** Merging the PR creates the Flux Kustomization and the Job, and the first run starts
on that reconcile. The owner only has to confirm with
`flux --context admin@ai get kustomizations s2s-phase4-probe` (Ready) and `get job` as above.

**Reading TokenReview results** (probe output):

- A refusal carrying `status.error` is a **503**, uncached (the signed plan's rule; the brief 401
  deviation was withdrawn).
- `authenticated=true` together with `status.error`, or a malformed body, is also a **503**.
- The positive cache holds for at most 60 s, and `exp` is rechecked after the review.
- Concurrent same-token misses share one review (single-flight).

### Drills (plan, "Verification and drills")

The owner runs these, with `K="kubectl --context admin@ai -n strive-ailab"` (the harness, HelmRelease
`strive`) and `G="kubectl --context admin@ai -n strive-gatekeeper"` (gatekeeper's pods, ConfigMap and
HelmRelease `gatekeeper`).

- Run drills 1, 3 and 4 after the probes pass, in any order. Drill 2 keeps the harness up; it
  freezes Flux for its window and moves the ten services and four workers between preshared and
  projected tokens.
- Drills 1 and 4 take the harness out of service (the freeze block of the darken commands). Drill 1
  does it first: otherwise the harness would get 401s from the replica that refuses it.
- **Restore the harness afterwards** (only once the drill is over). `flux-resume.sh --after-drill`
  lands the current platform main through the gates described under "Resuming the release", then
  scales the harness back to 1. Then run the full probes.

```sh
scripts/s2s/flux-resume.sh --after-drill
scripts/s2s/phase4-probes.sh
```

**1. Cold start, and deletion and restore during a roll.** Expected:

- A gatekeeper that boots without extras serves only the base, and `svc-harness` gets 401.
- A pod that already loaded the extras keeps them.
- Restoring them needs a roll.

```sh
K="kubectl --context admin@ai -n strive-ailab"
G="kubectl --context admin@ai -n strive-gatekeeper"
# Freeze top-down (each parent re-applies its children and drops a hand-set suspend; the
# Kustomization re-applies the HelmRelease and clears its suspend). This also keeps Helm off the
# ConfigMap mid-drill.
kubectl --context admin@ai -n flux-system patch kustomization flux-system --type=merge -p '{"spec":{"suspend":true}}'
kubectl --context admin@ai -n flux-system patch kustomization platform --type=merge -p '{"spec":{"suspend":true}}'
kubectl --context admin@ai -n flux-system patch kustomization platform-app --type=merge -p '{"spec":{"suspend":true}}'
$K patch helmrelease strive --type=merge -p '{"spec":{"suspend":true}}'
$K scale deployment/harness --replicas=0
# Freeze the gatekeeper release too, the same way: it owns the ConfigMap, so this keeps Helm off it mid-drill.
kubectl --context admin@ai -n flux-system patch kustomization platform-gatekeeper --type=merge -p '{"spec":{"suspend":true}}'
$G patch helmrelease gatekeeper --type=merge -p '{"spec":{"suspend":true}}'
scripts/s2s/phase4-probes.sh --gatekeeper-only                            # baseline: PASS on both replicas
A=$($G get pod -l app.kubernetes.io/name=gatekeeper -o jsonpath='{.items[0].metadata.name}')
B=$($G get pod -l app.kubernetes.io/name=gatekeeper -o jsonpath='{.items[1].metadata.name}')
# Delete the extras (non-secret: grants only), but ONLY once a copy to restore from is saved. The copy
# goes to the MAIN checkout's gitignored kubernetes/infra/_out/ (a worktree has none), so run this
# from an ailab checkout. On "STOP", nothing was deleted: do not go on.
OUT="$(cd "$(git rev-parse --git-common-dir)/.." && pwd -P)/kubernetes/infra/_out"
git -C "${OUT%/kubernetes/infra/_out}" check-ignore -q kubernetes/infra/_out/x && mkdir -p "$OUT" || OUT=
SAVE="${OUT:-/nonexistent-ailab-out}/gatekeeper-registry-extras-drill.yaml"
$G get configmap gatekeeper-registry-extras -o yaml > "$SAVE" && grep -q '^kind: ConfigMap' "$SAVE" \
  && $G delete configmap gatekeeper-registry-extras || echo "STOP: no verified copy at $SAVE; nothing deleted" >&2
scripts/s2s/phase4-probes.sh --gatekeeper-only --no-registry-check        # PASS: both pods kept the extras they loaded
# Cold start: restart A without the ConfigMap (the mount is optional: true).
$G delete pod "$A"
$G rollout status deployment/gatekeeper --timeout=300s
C=$($G get pod -l app.kubernetes.io/name=gatekeeper -o name | sed 's|^pod/||' | grep -vx -e "$A" -e "$B")
scripts/s2s/phase4-probes.sh --replica "$C" --expect-refused              # PASS: extras_sha empty, svc-harness 401
scripts/s2s/phase4-probes.sh --replica "$B" --gatekeeper-only --no-registry-check   # PASS: B still serves svc-harness
# Restore the ConfigMap. There is no reload: C keeps refusing until it is rolled.
sed -e '/^  resourceVersion:/d' -e '/^  uid:/d' -e '/^  creationTimestamp:/d' "$SAVE" | $G create -f -
scripts/s2s/phase4-probes.sh --replica "$C" --expect-refused              # PASS: still refused
$G rollout restart deployment/gatekeeper
$G rollout status deployment/gatekeeper --timeout=300s
scripts/s2s/phase4-probes.sh --gatekeeper-only                            # PASS on both: extras_sha = the ConfigMap again
```

The resume is the script, as everywhere in this runbook: `flux-resume.sh --after-drill` (above) resumes
the gatekeeper release too, as its step 1c: Kustomization `flux-system/platform-gatekeeper` first, then
HelmRelease `strive-gatekeeper/gatekeeper` only if its `.spec.suspend` still reads true (the
Kustomization's re-apply normally clears it), and it waits for Ready at the landed commit before
`platform-app` moves. The drill merged nothing, so the commit it lands is platform main now.

**2. Rollback after #2125 (config only; the harness stays up).** The rollback operators would actually
use. It moves the ten Python services and the four workers back to preshared client secrets and
forward again, keeps every image, and keeps the harness on its projected token.

- **The image rollback is retired** (plan D13, 2026-10-07). No image older than AG1a may run once the
  auth fixes are live. The pre-Phase-3 gatekeeper rejects `composite` (V49). After A6.4 (Keycloak
  enforces S256 PKCE for gatekeeper), an older image cannot log users in.
- **The harness stays up.** The legacy web panel is gone (L3a-L3d, platform #2153-#2157), so
  `harness.enabled: false` would leave the assistant dark for the whole window. Instead,
  `ailab-s2s-registry.yaml` stays in `valuesFiles`, so gatekeeper stays `composite` with its TokenReview
  RBAC, and `svc-harness` keeps its extras entry.
- **The rollback's material.** While D5 (a) holds, the ten `<svc>-secrets` `gatekeeper-client-secret`
  values stay in the cluster, inert. They are what this rollback restores. Deleting them (platform #2176)
  retires this rollback; record that in ADR-034 when it happens.

**The rollback PR** (platform, owner-merged: `gatekeeper-secrets.enc.yaml` is protected; `approve-pin`).
Drill 2 used #2198 as the worked example:

- `deploy/secrets/ailab/gatekeeper-secrets.enc.yaml`: a `sops` edit of the **current** file that
  changes only `service-registry`. It sets it to the pre-#2125 registry: the ten entries, hashes only,
  read locally from #2125's parent revision. Every other key and every recipient stays as on main.
  - That revision is encrypted only to the age key retired on 2026-10-08. Open it with the archived
    key: `age -d -i kubernetes/infra/_out/age.agekey -o <0600 temp file>
    kubernetes/infra/_out/age-retired-20261008.agekey.age`. Delete the temp file afterwards.
  - Check, printing only names and OK/FAIL:
    - the decrypted documents before and after differ only in `service-registry`;
    - each argon2 hash verifies against the matching `<svc>-secrets` value.
- `deploy/helm/values/providers/ailab.yaml`:
  - each of the ten services gets `serviceAccountToken: { gatekeeper: { enabled: false } }`. Use a
    positive value, never `null`: CI renders with Helm 3 and helm-controller applies with Helm 4,
    which treat a parent `null` over a subchart default differently;
  - the harness line stays;
  - `serviceRegistry.checksum` is recomputed from the new ciphertext;
  - every image digest is unchanged.
- The four worker manifests (`deploy/components/workers/*-worker.yaml`): back to
  `GATEKEEPER_CLIENT_SECRET` and the `default` ServiceAccount (a `git revert` of #2125's hunks).
- CI contracts: `deploy/helm/scripts/tests/check-s2s-token-mode-contract.sh` grades the workers as
  preshared for the window. In #2198 this was `AILAB_TOKEN=()`.
- Before the window, hold every open platform PR with `no-automerge`, and open a window issue
  labelled `rollout-freeze`.

Freeze top-down. `platform-secrets` is frozen too, because the PR edits a Secret, and it is resumed
first. The gatekeeper release (`platform-gatekeeper`, a sibling of `platform-app` since the A.2
cutover) is frozen too: the PR changes the registry and its checksum, and a sibling is not held by its
suspended parent. The harness is not scaled:

```sh
K="kubectl --context admin@ai -n strive-ailab"
G="kubectl --context admin@ai -n strive-gatekeeper"
kubectl --context admin@ai -n flux-system patch kustomization flux-system --type=merge -p '{"spec":{"suspend":true}}'
kubectl --context admin@ai -n flux-system patch kustomization platform --type=merge -p '{"spec":{"suspend":true}}'
kubectl --context admin@ai -n flux-system patch kustomization platform-secrets --type=merge -p '{"spec":{"suspend":true}}'
kubectl --context admin@ai -n flux-system patch kustomization platform-app --type=merge -p '{"spec":{"suspend":true}}'
$K patch helmrelease strive --type=merge -p '{"spec":{"suspend":true}}'
kubectl --context admin@ai -n flux-system patch kustomization platform-gatekeeper --type=merge -p '{"spec":{"suspend":true}}'
$G patch helmrelease gatekeeper --type=merge -p '{"spec":{"suspend":true}}'
```

**Only after the PR has merged**, resume with `flux-resume.sh --after-config`. It runs gates 1-7
under "Resuming the release":

1. It resumes `platform-secrets` first and requires it to have applied the merge (gate 3) before
   anything else moves.
2. It resumes `platform-gatekeeper` and the `gatekeeper` HelmRelease (step 1c) and requires the
   gatekeeper upgrade to the merge: the new registry checksum rolls gatekeeper here, so the services
   come back to a gatekeeper that already serves the registry they expect. The block below reads
   that roll (`rollout status`), the probes and the mint counts.
3. It lands `platform-app` and the HelmRelease.
4. It requires the harness rollout.
5. It resumes `platform`, then the root.

A cluster without Kustomization `platform-gatekeeper` (before the A.2 cutover, or after a platform
revert of it) stops the script at step 1c by design: that world's resume is the runbook revision that
shipped with it, not this one.

```sh
scripts/s2s/flux-resume.sh --after-config --sha <the PR's merge commit>
$G rollout status deployment/gatekeeper --timeout=600s
scripts/s2s/phase4-probes.sh --expect-refused
kubectl --context admin@ai get clusterrole,clusterrolebinding strive-gatekeeper-gatekeeper-tokenreview
for p in $($G get pod -l app.kubernetes.io/name=gatekeeper -o name); do
  echo "$p $($G logs "$p" -c gatekeeper --since=30m | grep -c service_token_minted)"
done
$K get externalsecret strive-pg-harness-dsn
```

Then confirm that the Secret carries the committed registry. Compare the sha256 prefix of the live
`gatekeeper-secrets` `service-registry` with that of the committed one, decrypted locally (names and
hashes only, never the values).

Expected after the rollback:

- Each gatekeeper pod logs `service_registry loaded ... clients=10` and
  `service_registry_extras loaded ... merged=1 refused=10`: the ten colliding extras entries are
  refused with `client_id_in_base`, and `svc-harness` is merged.
- The ten services and four workers carry `GATEKEEPER_CLIENT_SECRET` and no projected token. The
  harness keeps its token.
- `phase4-probes.sh` FAILs only `registry` with `client_id_in_base=10`. That is this state by design,
  and no alert rule fires on it. Every harness check passes.
- No `service_token_rejected` lines in gatekeeper's Loki stream after the roll, and every client
  that mints does so again within a minute.

**The re-forward** is one PR that restores the pre-rollback state: `service-registry` back to
`services: []`, and the values, worker manifests and contracts back to token mode.

- If no other commit touched `gatekeeper-secrets.enc.yaml` since the rollback, a
  `git revert -m 1 <rollback merge>` is exactly that: drill 2's #2200 had a tree byte-identical to the
  pre-rollback main.
- Otherwise use a `sops` edit of the current file. Never `git revert` a SOPS file that another commit
  touched since.

Use the same freeze and the same two-step resume (`--after-config`). Expected:

- gatekeeper `clients=0` and `merged=11 refused=0`;
- `extras_sha` equals the ConfigMap hash;
- each of the ten services and four workers mints through its projected token;
- `phase4-probes.sh` ALL CHECKS PASSED;
- `report-ailab-pin-drift` shows 0 torn.

The rollback never drops the registry file, so the plan's C8a step (restore the registry file first)
and its artifact-versus-spec race do not arise.

**Drill 2 record (2026-10-08, plan C1-C11 as redesigned, ruling R22).** Both directions ran back to
back in quiet hours. The harness was up throughout; it never went dark.

| | Rollback (C4', #2198 `ce7bb034`) | Re-forward (C8b, #2200 `800fb378`) |
|---|---|---|
| Freeze (top-down) | 20:10:22Z | 20:47:19Z |
| PR merged | 20:14:21Z | 21:00:19Z |
| Source at the merge | 20:14:56Z | 21:01:00Z |
| `platform-secrets` applied, registry checked | 20:15:07Z, `77b3ada0` (10 entries) | 21:01:09Z, `a163d50c` (0 entries) |
| Gatekeeper rolls | 1 (pods 20:16:13Z, 20:16:23Z) | 1 (pods 21:04:52Z, 21:05:06Z) |
| Gatekeeper registry | `clients=10`, `merged=1 refused=10` | `clients=0`, `merged=11 refused=0` |
| First mint per client after the roll | 20-54 s (profile 8 min, a rare minter; deepagent and sentinel minted nothing in the window) | 22-94 s (21:05:14Z-21:06:26Z) |
| Rejected mints, ten services | 0 | 0 |
| Rejected mints, four workers | 0 | 0 |
| Parents resumed | `platform` 20:17:12Z. The root resumed, but the then-gate gave a false STOP (fixed in ailab #1161) | `platform` (generation 25), then the root (generation 9, ailab `dee98e57`), about 21:06Z |
| Probes | only `registry` `client_id_in_base=10` (by design) | ALL CHECKS PASSED |
| Hold or snapshot | 20:17-20:45Z: TokenReview refused, mismatch and unavailable 0; `/auth/token` 401 and 403 0; edge 5xx 0; PKCE canary OK | 20 min: TokenReview authenticated only; `/auth/token` 200 only; edge 5xx 0; pin drift 0 torn; PKCE canary OK |

The only `service_token_rejected` and `invalid_client` lines in either window are the probe runs'
deliberate refusals. Per probe run, that is six 401s and seven `unauthorized_client` 403s per replica.

**3. Token rotation.** Both tokens rotate in place. The kubelet replaces a projected token after
about 80% of its lifetime, so about 48 minutes for a one-hour token. For each token, observe a
fingerprint change (12 hex of its sha256, never the token), then drive an uncached mint past both
caches. A new token digest misses the positive cache (keyed by `sha256(token)`) and the negative
cache (keyed by `(sha256(token), client_id)`) by construction.

The harness token:

```sh
hfp() { $K exec deploy/harness -c harness -- node -e 'const c=require("crypto"),f=require("fs");const t=f.readFileSync("/var/run/secrets/tokens/gatekeeper/token","utf8").trim();const p=JSON.parse(Buffer.from(t.split(".")[1],"base64url"));console.log(c.createHash("sha256").update(t).digest("hex").slice(0,12),"iat="+p.iat,"exp="+p.exp)'; }
gkm() { for p in $($G get pod -l app.kubernetes.io/name=gatekeeper -o name); do echo "$p"; $G exec "$p" -c gatekeeper -- python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:5000/metrics',timeout=5).read().decode())" | grep -E '^gatekeeper_tokenreview_(total|cache_total)\{'; done; }
hfp; gkm   # note the fingerprint and the counters
# repeat hfp every 5 minutes until the fingerprint changes (about 48 min after its iat), then:
gkm        # counters before
# make the harness call gatekeeper: run one @api journey (api-greet) against https://strive.place
gkm        # after
```

The harness token passes when:

- the fingerprint changed;
- the journey passed;
- after the change, a replica counted a positive-cache miss and an `authenticated` review.

Gatekeeper's own reviewer token. The probes print it per replica as `OWNTOKEN fp=… iat=… exp=…`:

```sh
scripts/s2s/phase4-probes.sh --gatekeeper-only | grep -E '^== Replica|OWNTOKEN|k8s-mint'   # note each fp
# re-run until a replica's fp changes (about 48 min after its iat), then once more in full:
scripts/s2s/phase4-probes.sh --gatekeeper-only
```

It passes when that replica's `OWNTOKEN fp` changed and its `k8s-mint` PASSes:

- `k8s-mint` counts a fresh TokenReview on that replica. Each run mints a new token, so it misses
  both caches, and gatekeeper re-reads its own token for every uncached review (GC1).
- **Caveat:** the API server extends the lifetime of automount tokens (on by default), so the
  previous own token stays valid after the rotation. This drill shows that rotation is tolerated;
  it cannot show that the old token was refused.

**4. Revocation, with a surviving probe.**

```sh
# terminal 1: holds a token bound to the CURRENT harness pod (a TokenRequest with
# --bound-object-kind Pod, which dies with the pod as its projected token does), checks that
# both replicas accept it, then watches for the pod to go
scripts/s2s/phase4-probes.sh --revocation-drill
# terminal 2, when terminal 1 prints "Revoke now" (top-down: the parents, then the Kustomization,
# then the HelmRelease):
kubectl --context admin@ai -n flux-system patch kustomization flux-system --type=merge -p '{"spec":{"suspend":true}}'
kubectl --context admin@ai -n flux-system patch kustomization platform --type=merge -p '{"spec":{"suspend":true}}'
kubectl --context admin@ai -n flux-system patch kustomization platform-app --type=merge -p '{"spec":{"suspend":true}}'
$K patch helmrelease strive --type=merge -p '{"spec":{"suspend":true}}'
$K scale deployment/harness --replicas=0
```

Revoke promptly: the pod must be gone at least 30 s before the held token expires
(`PHASE4_REMOVAL_MARGIN_SECONDS`).

Terminal 1 then polls each replica every 5 s with the held bearer until the token's own `exp`. The
script decodes `exp` from the token without printing it.

- **The held token's `--duration`** is `PHASE4_HELD_TOKEN_SECONDS` (default 600 s: the drill runs
  about 10 minutes after the mint). The API server refuses less than 600 s.
- **The cap.** The duration must be at or below `PHASE4_MAX_WATCH_SECONDS` (default 900 s), the
  longest the drill watches. Otherwise the script refuses to start (exit 2).
- **INCOMPLETE.** If the API server still issues a token that outlives the cap, the drill stops
  before any probe and before the "Revoke now" prompt. It prints `INCOMPLETE: token lifetime not
  fully observed (exp in Ns > cap Ms)` and exits **3**. That is never a pass: a partial watch says
  nothing about the rest of the lifetime. Re-run with `PHASE4_MAX_WATCH_SECONDS` raised to cover the
  issued lifetime; the message gives a value.

It passes when every replica:

- refuses the bearer within 90 s of the pod's removal (`PHASE4_REVOCATION_BOUND`: the 60 s
  positive cache plus polling);
- never accepts it again before the token's expiry: a 200 after the replica's first refusal fails
  the drill at once;
- refuses it in each of the last two rounds before the expiry. A round counts only if every
  replica refused in it; any other round resets the count.

An attempt with no HTTP answer (a transport or exec failure, `MINT 0`) is neither a refusal nor an
acceptance. Three in a row on one replica fail the drill as "could not observe"
(`PHASE4_MAX_NO_ANSWER`).

The refusal is a **503** `temporarily_unavailable`, not a 401: TokenReview reports the missing pod
in `status.error`, and gatekeeper never reads that as a verdict (GC4). Then restore the harness.

The other two revocation bounds need no drill of their own:

- **Minted JWTs.** Every one carries `exp - iat` ≤ 300, as `k8s-mint` asserts. With weld-auth's
  30 s skew, a JWT minted just before the revocation is dead within 330 s.
- **"Removing the entry gives 401 on each replica after the roll."** This is drill 1's
  `--expect-refused` on the rolled replica.

Never run these from a worker that holds owner credentials (D1), and never print a token.
