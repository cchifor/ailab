# Runbook: pi-web (Pi coding agent UI)

**<https://pi.chifor.me>**, namespace `pi-web`, manifests `kubernetes/apps/apps/pi-web/`. Upstream:
<https://github.com/agegr/pi-web> (MIT), a Next.js UI over the Pi coding agent. Decision record: ADR 0046.

> **Before signing anything in:**
> - **Never sign in an account that is an llm-router seat** (a ChatGPT login behind `pool-codex`, a Claude login behind
>   the router's Claude accounts). Two holders refreshing one login is the suspected cause of the 2026-09 Codex seat
>   revocations. Use an account that only pi-web holds.
> - **The "Anthropic (Claude Pro/Max)" sign-in fails by design.** Claude is reached only through llm-router (ADR 0046):
>   the pod cannot connect to Anthropic, so the sign-in's token exchange is refused and nothing is stored.

**This pod runs model-authored shell commands.** It holds the router key and every subscription signed in here.
Treat it like a dev-worker shell.

## Topology

```
browser ─▶ Cloudflare Access (allow_me, 8h) ─▶ cloudflared ─▶ Service pi-web:80 ─▶ pod :30141
                                                                   │
              router.chifor.me (edge VIP .51 → edge-proxy :8443) ◀─┤
              the internet on 443/80, minus private ranges and Anthropic ◀─┘
```

- From the LAN the name resolves to Cloudflare as well (`lan_dns: false`). The edge VIP (WAN 443 is forwarded to it)
  also serves the name, behind Authelia `admins`; that is the path `just edge-smoke` checks.
- pi-web's own password (`PI_WEB_PASSWORD`) is unset: Access is the per-person gate. pi-web refuses API requests whose
  Host is not `pi.chifor.me` and browser requests from a foreign Origin.

## Models

Seeded at every pod start by the `seed-config` init container (`seed/seed-config.mjs`) into
`~/.pi/agent/models.json` and `settings.json` on the PVC:

| Provider | API | Models |
|---|---|---|
| `llm-router-local` (the default) | chat completions | `qwen3.8-27b` (cloud hosts; no answer at night, ADR 0044) |
| `llm-router-claude` | native Messages (`/v1/messages`), `X-Router-Route: pool-claude` (ADR 0047) | `opus`, `sonnet`, `haiku`, `fable` |
| `llm-router-codex` | Responses, `X-Router-Route: pool-codex` | `gpt-6-astra`, `gpt-6-sol`, `gpt-6-luna`, `gpt-5.6-luna` |

- The init container **replaces** these three providers and leaves every other provider in `models.json` alone. In
  `settings.json` it only fills in keys that are absent, so the owner's choices in the UI stick.
- **`extensions` and `packages` are managed per entry** (ADR 0047). The seed records the entries it wrote in
  `~/.pi/agent/pi-web-seed-state.json` and upgrades or removes only those when `settings.defaults.json` changes. An entry
  the owner added or changed is kept, an owner entry for the same package wins over the default, and a managed entry
  the owner deleted is not re-added. The same holds per agent for `subagents.agentOverrides` and per key for
  `extensions/subagent/config.json`.
  - Deleting or emptying `settings.json` or `config.json` brings the defaults back. A missing or empty file is never
    read as the owner removing entries.
  - If the state file is damaged, the pod stops in Init and says so: fix it, or delete it. After a deletion, entries
    equal to a current default count as the seed's again. An entry that differs, such as an older package version,
    stays the owner's: upgrade or remove it by hand.
- A provider added by hand under one of these three ids is overwritten at the next start. Use another id.
- **Adding a router model:** add it to `seed/models.router.json`, extend `scripts/tests/test_pi_web_seed.py`, open a
  PR. The pod picks it up when it rolls (the ConfigMap name changes, so the merge rolls it).
- **Not offered (2026-12-11):** `gpt-6.1-sol`, `gpt-6.1-terra`, `gpt-5.6-sol`, `gpt-5.6-terra`. The router serves them
  by name from its pay-per-use OpenAI API account, which refused Pi's requests (Responses: `prompt_cache_key` and
  `include` unsupported; chat completions: an upstream 400 the router does not show). Re-test with
  `pi -p --model llm-router-codex/<id>` in the pod after a router change before seeding them.

### Claude over native Messages

Claude requests go to the router's `POST /v1/messages` on route `pool-claude`, which serves them through the unmodified
Claude Code on a subscription seat (ADR 0047). Signed thinking is replayed between turns and the history is cached:
expect about 2 uncached input tokens per turn.

- **The extension** `/etc/pi-web/extensions/router-claude-messages.js` (from `seed/extensions/`, read-only) registers
  the stream of `llm-router-claude`, so it shapes every request of that provider: turns, compaction summaries and
  subagent children alike (Pi's request hooks miss the last two).
  - It removes what a seat refuses: the `anthropic-beta` header, cache hints on system blocks and tools, a top-level
    `thinking`, and `metadata`.
  - It keeps the message-level cache hints and signed thinking.
    Only the newest message hint is kept, rewritten to a plain `{type: "ephemeral"}` (no `ttl`: Anthropic refuses a 1h breakpoint after a 5m one); only an object with `type: "ephemeral"` counts as a hint (a null, empty or malformed `cache_control` is removed and does not take the slot).
    (pi-web turns long cache retention off, so Pi sends no `ttl` today; this is defensive.)
  - It sends the request's own session id as `thread-id` (a subagent child has its own), when the id is one the
    router accepts.
  - The seed lists it in `settings.json` `extensions`. If the owner removes it there, Claude requests fail.
- **Placement:** pool-claude has `placement: conversation`. One Pi session stays on one seat, keeping its cache, and
  moves only when that seat is busy. Check or change it with
  `python scripts/llm-router/claude-native-config.py placement|unplace` (a dry run unless `--execute`).
- **Effort** is Pi's thinking level, sent as `output_config.effort` (`minimal` goes as `low`). haiku has none: the
  router refuses an effort for it.
- **"Model backend unavailable"** on a Claude model is the router refusing the request after its stream started. Find
  the reason in the router journal for the pi-web key (`key_3dfcf9522542`): `UNSUPPORTED_SEAT_REQUEST` names what was
  refused, and `UNSUPPORTED_MESSAGES_REQUEST` (a 400) is a field the router's Messages schema does not accept. Typical
  causes:
  - the extension is missing from `settings.json` `extensions`, or failed to load (the pod log says so at session
    start);
  - a Pi upgrade added a new request field. Extend the extension test-first
    (`scripts/tests/test_pi_web_extension.py`).
- **Request size:** the router takes at most 2 MiB per Messages request. A very long session can pass that; compact it
  (`/compact`) or start a new session.
- **`/compact` says "Nothing to compact"** when everything after the first message is under ~20k tokens: Pi keeps the last ~20k tokens and cuts only between messages. That is correct behaviour, not a fault.

### Adding a Claude subscription

Add it to **llm-router**, not here: a new account under the router's Claude subscription provider (the router
console, Settings → Plugins → provider-claude-subscription; `docs/runbooks/llm-router.md`). pi-web asks for Claude
by model name, so a new account in the router's Claude pool serves pi-web at once. A new Claude model *name* needs a
seed PR as above.

### Signing in another subscription (Codex, Copilot, Gemini, ...)

Models panel → the provider → sign in. The browser opens the provider's page; after approving, copy the **final URL**
(or the code it shows) and paste it back into pi-web. The callback cannot reach the pod directly, so the paste is the
normal path. Credentials land in `~/.pi/agent/auth.json` (mode 600) on the PVC and survive restarts and upgrades.

### Pi packages

Seeded as managed `packages` entries (ADR 0047), installed by Pi at start into `~/.pi/agent/npm` (a failed install is
a warning; Pi retries on the next start):

| Package | Adds |
|---|---|
| `pi-subagents@0.90.0` | the `subagent` tool, loaded on request (below): single, parallel and chained children, background runs, workflows |
| `@narumitw/pi-plan-mode@0.66.0` | `/plan`: read-only planning, then "Implement here" or "Start fresh and implement" |
| `@juicesharp/rpiv-todo@2.16.0` | the `todo` tool: a task list the agent keeps across a session |

- **Restrictions** (`settings.json` `subagents.agentOverrides`, `~/.pi/agent/extensions/subagent/config.json`): the
  agents that run other CLIs (`claude-code*`, `codex-exec*`, `cursor-agent*`) and `researcher`/`evidence-auditor` are
  disabled; remote machines, session sharing, agent management and panes are off; no durable schedules; no nesting;
  `globalConcurrencyLimit` 4 per run, `maxActiveAsyncRunsPerSession` 2, `maxSubagentSpawnsPerSession` 32 (ADR 0048).
  `subagent({action:"list"})` shows delegate, oracle, reviewer, scout and worker.
- **Ownership:** the seed changes only entries it wrote. Removing a package in the plugins panel, or an override or
  config key by hand, sticks; an owner's own value for an agent or key wins over the seed's. The model can edit these
  files too (it has `bash` and `write` on the volume), and the seed cannot tell that from the owner: its log names
  every restriction key that is not the seed's (`seed-config: ... "<key>" is the owner's and kept ...`, key names
  only). A line there you did not expect means the model changed a limit: put the seed's value back by hand.
- **Children on Claude** run through the same extension stream, each its own router conversation. A wide fan-out on
  Claude models queues at the router once 8 requests run (pool-claude's limit).
- **Updating a pin:** a PR changing `seed/settings.defaults.json`, after reading the package's diff (install
  scripts, network calls, child processes); then re-run the checks under Verification.

### Subagents: `Agent` by default, pi-subagents on request

Two tools hand work to a child session (ADR 0048, amending ADR 0047 decision 2a):

| Tool | From | What it is for | Where the child shows |
|---|---|---|---|
| `Agent` (+ `get_subagent_result`, `steer_subagent`, `stop_subagent`) | pi-web, built in | everyday delegation; profiles `explore`, `plan`, `general-purpose`; several background calls for parallel work | a pi-web session of its own: the card opens it as a right-panel tab; the Agents switcher shows model, tokens and cost per child |
| `subagent` | pi-subagents | its agents (`scout`, `worker`, `reviewer`, `oracle`, `delegate`), workflows, chains, review loops, councils | nowhere in pi-web (its files sit next to the parent's session file); a generic tool card |

- **`Agent`** is on through Settings › Agents › "Enable Pi Web built-in sub-agents" (`builtInEnabled` in
  `~/.pi/agent/agents/settings.json`). That switch is **the owner's**: the seed never writes it, and a reset volume falls
  back to pi-web's default, off. The seed manages only `maxConcurrent: 2` (children running at once per parent; more
  queue). pi-web reads that file with a plain `JSON.parse` and treats any failure as "off", so the seed writes strict
  JSON with `version: 1` and leaves a file it cannot parse that way, or with another `version`, untouched with a log
  line (the pod still starts). Fix or remove such a file, then set the switch again.
- **pi-subagents** declares only its loader, `subagents_enable`, until the model calls it (`toolActivation: dynamic`).
  `subagent` is declared from the model's next request on, in the same turn: Pi re-declares the tools under a new
  leading system message (our models allow no mid-conversation tool change), which costs one prompt-cache miss. The
  model can call it in the same prompt. From then on that session declares both tools.
- **Which one the model picks** comes from the seeded `~/.pi/agent/AGENTS.md` (from `seed/agents.global.md`): `Agent` for
  "a subagent" and parallel work, `subagents_enable` only when the user asks for pi-subagents, one of its agents or a
  workflow. Without it, Claude Haiku loaded pi-subagents for a plain "use a subagent" request (2 of 2). The seed manages
  the file whole: an edit makes it yours (and logged), and deleting the seed's copy sticks.
- **Limits are guardrails, not a boundary.** The agent has `bash` and `write` on the volume and can change any of these
  files; the boundaries are the NetworkPolicy, the absence of other CLIs in the image, and the router key.
- **Agent authoring** goes through pi-web's Agents panel (pi-subagents' own `create`/`update`/`enable` actions are off).
  It writes to `~/.pi/agent/agents/`, which pi-subagents also reads, so a profile made there is a pi-subagents user
  agent as well.
- **Existing sessions** (from before 2026-12-13) keep the `subagent` tool they already declared and get the loader and
  the new `AGENTS.md` added: one cache miss on their next turn, then as before. New sessions start with `Agent` and the
  loader only.
- **A finished child's own tab after its parent was released** (10 idle minutes, or a restart) runs on a runtime of its
  own, without the Claude extension: its requests reach the router unshaped, with no `thread-id` (the router drops the
  beta header and cache hints and logs `request.parameters_adjusted`). On Haiku that works (pre-merge gate,
  2026-12-13); reasoning models (Sonnet, Opus, Fable) may be refused, since a top-level `thinking` is not dropped.
  **Continue a child through its parent:** open the parent first, or ask it to resume the child.
- **Upgrade checks** on every pi-web or pi-subagents bump (Upgrades, below):
  - pi-web: in `/app/.next/server/chunks/`, `builtInEnabled` still gates `Agent` (`!0===...builtInEnabled`), the
    `maxConcurrent` default and range (`:10`, 1 to 32) and the per-parent queue are unchanged, and the settings file is
    still `~/.pi/agent/agents/settings.json` with `version: 1`. `GET /api/subagents/settings` must answer
    `maxConcurrent: 2`.
  - pi-subagents: every key of `seed/subagent.config.json` still exists with the same meaning: `SUBAGENT_FEATURES` in
    `src/shared/disabled-features.js`, `FAIL_CLOSED_CONFIG_KEYS` and `validateConfig` in `src/extension/config.js`, the
    spawn and depth resolvers in `src/shared/types.js`. A key it rejects fails closed: pi-subagents does not load. Run
    its own `loadConfig()` over the seeded file in the new image, as the pre-merge gate of ADR 0048 did.
  - `toolActivation: dynamic`: a fresh session, the same session after one turn, after the idle release and after a
    restart must show `Agent` and `subagents_enable` active and `subagent` inactive (pi-web's read-only
    `POST /api/agent/<id>` `{"type":"get_tools"}`); then run tests 8a and 8b of the browser suite.

## The router key

- `key_3dfcf9522542`, "pi-web all routes (ailab pi.chifor.me, ns pi-web)", `routes: all` (including the pay-per-use
  `pool-claude-api`), **expires 2027-12-11**.
- Escrowed only in `kubernetes/apps/apps/pi-web/router-key.sops.yaml` (Secret `pi-web-router-key`, key
  `router-key`), mounted read-only at `/run/secrets/pi-web/router-key`. Pi runs `apiKey: "!cat ..."` once and caches
  the result for the life of the process (`resolve-config-value.ts`), so a new key needs a pod restart.
- Its requests show in the router journal and trajectories under that key
  (`GET /admin/v1/trajectories?principal=key:key_3dfcf9522542`).
- **Rotate** (before expiry, or on suspicion):
  1. `POST /admin/v1/keys` with `{"name": "...", "routes": "all", "expiresInDays": 365}` under the admin bearer
     (`kubectl --context admin@ai -n llm-router get secret llm-router-auth`, field `admin-token`), then
     `POST /admin/v1/keys/reveal/<revealId>`. Never echo the token or print it in a log.
  2. **The plaintext never enters the repository.** Write the Secret (`stringData.router-key`) to a mode-0600 file in a
     private temp directory outside any checkout (sops on Windows cannot read stdin), then
     `sops --encrypt --filename-override kubernetes/apps/apps/pi-web/router-key.sops.yaml --input-type yaml --output-type yaml <tmpfile> > kubernetes/apps/apps/pi-web/router-key.sops.yaml`
     from the repo root, with `SOPS_AGE_KEY_FILE` set to the main checkout's `kubernetes/infra/_out/age.agekey`.
     Check the output carries `ENC[AES256_GCM` and decrypts to the same token, then delete the temp file, on failure
     too. On Linux, pipe the Secret to `/dev/stdin` instead and skip the file.
  3. PR. After the merge, wait about a minute for the kubelet to update the mounted file, then restart (below) so Pi
     reads it again.
  4. `DELETE /admin/v1/keys/<old id>` once the new key shows in the journal. Update the id here and in ADR 0046.

## Restart

Scale through zero, so the old pod is gone before the new one starts:

```bash
K="kubectl --context admin@ai -n pi-web"
$K scale deploy/pi-web --replicas=0 && $K wait --for=delete pod -l app=pi-web --timeout=90s && $K scale deploy/pi-web --replicas=1
```

- Not `kubectl delete pod`: the ReplicaSet starts the replacement during the old pod's 30 s grace period. On the same
  node (the volume is RWO, which allows that), the new pod's `seed-config` can then read `models.json` while the old
  server is still writing it, and an edit made in that moment is lost.
- Not `kubectl rollout restart`: Flux removes its annotation at the next reconcile, which is a second restart.
- Flux sets `replicas: 1` again at its next reconcile, so a forgotten scale-up heals itself.

## The pod is stuck in Init

`seed-config` stops the pod, `Init:CrashLoopBackOff`, rather than overwrite a `models.json` or `settings.json` it
cannot parse. It reads them as leniently as Pi does: a BOM, `//` comments and trailing commas are fine, and an empty
file counts as `{}`. Its rewrite drops comments. (`~/.pi/agent/agents/settings.json` never stops the pod: pi-web
already reads a broken copy as "built-in subagents off", so the seed leaves it and logs it; see "Subagents".) Its log
names the file and the line and column, never the contents:

```bash
kubectl --context admin@ai -n pi-web logs deploy/pi-web -c seed-config
```

While it is stuck, the `apps` Flux Kustomization (`wait: true`) reports not Ready, so later changes to that layer wait
too. There is no shell in the stuck pod. Repair the file from a pod on the same node (an RWO volume can be mounted
twice on one node), which meets the namespace's `restricted` policy:

```bash
K="kubectl --context admin@ai -n pi-web"
NODE=$($K get pod -l app=pi-web -o jsonpath='{.items[0].spec.nodeName}')
IMG=$($K get deploy pi-web -o jsonpath='{.spec.template.spec.containers[0].image}')
$K apply -f - <<POD
apiVersion: v1
kind: Pod
metadata: { name: pi-web-repair }
spec:
  nodeName: $NODE
  automountServiceAccountToken: false
  securityContext: { runAsUser: 1000, runAsGroup: 1000, runAsNonRoot: true, fsGroup: 1000, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: repair
      image: $IMG
      command: ["sleep", "3600"]
      securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: [ALL] } }
      volumeMounts: [{ name: home, mountPath: /home/node }]
  volumes: [{ name: home, persistentVolumeClaim: { claimName: pi-web-home } }]
POD
$K wait --for=condition=Ready pod/pi-web-repair --timeout=120s
$K exec -it pi-web-repair -- bash    # fix ~/.pi/agent/<file>; check it with: node -e 'JSON.parse(require("fs").readFileSync(process.argv[1],"utf8"))' <file>
$K delete pod pi-web-repair
```

The stuck pod retries on its own back-off. The restart above starts it at once.

## Upgrades

Renovate opens a PR for a new `ghcr.io/agegr/pi-web` tag. Read the upstream release notes, especially for a Pi
(`@earendil-works/pi-coding-agent`) version change. A Pi change can add request fields or change how Pi composes
providers (`registerProvider`, `onPayload`). The extension depends on both, so run a Claude prompt AND a `/compact` on
a Claude model after the upgrade, plus one subagent child on a Claude model: the router journal must show the child
under its own conversation key. Both containers must carry the same image (the tests check this).
The real-image test (`scripts/tests/test_pi_web_real_pi.py`, workflow `pi-web-real-pi`) runs on the Renovate PR itself: it
loads the seed extension with the new image's own Pi (`--network none`) and checks the request that leaves the stream
(newest message hint only, no `anthropic-beta` in any case, `thread-id`, route header). Read its result before merging. To
run it by hand: `PI_WEB_REAL_PI=1 python -m unittest scripts.tests.test_pi_web_real_pi -v` (docker; pulls the image).
After the merge the pod rolls (`Recreate`, a few seconds down). Then run the verification below, plus one prompt per
provider (`pi -p` in the pod, below).
A pi-web or pi-subagents bump also re-runs the subagent checks ("Subagents", upgrade checks, above).

## Storage

`/home/node` is the PVC `pi-web-home` (20Gi, `qnap-iscsi`, RWO): sessions, `~/.pi/agent` (models, settings,
`auth.json`), the agent's working directories (`~/pi-cwd/<date>/`). `/tmp` (2Gi) and the Next.js cache (512Mi) are
`emptyDir`. The root filesystem is read-only. `/app/.next` is an `emptyDir` copy of the image's build, made by the
`next-dir` init container at every start (43M plus Next's cache, 1Gi limit). It has to be writable because pi-web
replaces the build's published preview-mode secrets when it starts; on a read-only copy it only warns, and the
published value would let a request skip its Host and Origin checks.

Velero's schedules cover every namespace not excluded (`kubernetes/apps/backup/velero/helmrelease.yaml`): a nightly
file-system backup of the PVC kept 7 days, a weekly one kept 30. So **`auth.json`, with the sign-ins' refresh tokens,
is in those backups**, as every namespace's Secrets are. Signing a subscription out in pi-web does not remove it from
backups already taken; revoke it at the provider if that matters.

## Verification

```bash
K="kubectl --context admin@ai -n pi-web"
$K get pods                                            # pi-web-* 1/1 Running
$K logs deploy/pi-web -c seed-config                   # "providers ... merged ...", no error
$K logs deploy/pi-web -c pi-web | grep -i "could not rotate"   # nothing: the preview-mode secrets were replaced
$K exec deploy/pi-web -- sh -c 'ls -l ~/.pi/agent'     # models.json, settings.json: -rw-------
$K exec deploy/pi-web -- sh -c 'cat ~/.pi/agent/pi-web-seed-state.json'   # lists the managed entries, no "pending"
#   "agents-settings" lists maxConcurrent and NOT builtInEnabled (that switch is the owner's); "agents-md" lists AGENTS.md
$K exec deploy/pi-web -- sh -c 'cat ~/.pi/agent/extensions/subagent/config.json'   # the restrictions
$K exec deploy/pi-web -- sh -c 'cat ~/.pi/agent/agents/settings.json'      # version 1, maxConcurrent 2, the owner's builtInEnabled
$K logs deploy/pi-web -c pi-web | grep -iE "subagent config|failed to load|config\.[a-z]+ (must|is unknown|does not)"   # nothing
$K exec deploy/pi-web -- sh -c 'cd /tmp && pi list'    # the three packages, installed
# One prompt per provider, from inside the pod (the same Pi as the UI; `pi` is the wrapper on PATH):
for m in llm-router-local/qwen3.8-27b llm-router-claude/sonnet llm-router-claude/haiku llm-router-codex/gpt-6-astra; do
  $K exec deploy/pi-web -- sh -c "cd /tmp && pi -p --no-session --model $m 'Reply with exactly: ok'"
done
```

**Claude path:** the router journal shows these prompts on route `pool-claude`, status `complete`, with a conversation
key. **Checks in the browser** after a Claude change run as a suite, `scripts/browser/pi-web/` (Playwright in
docker compose; its README says how it reaches the app, what it asserts and what it costs):

```bash
PI_WEB_RUN_LIVE_UI_TEST=1 PI_WEB_ALLOW_RESTART=1 scripts/browser/pi-web/run.sh
```

It covers the Access redirect, the model picker, a long streamed Claude turn and a second turn, a bash tool call,
`/compact`, Codex, `/plan` and the todo tool, the two subagent paths (8a `Agent` by default, 8b pi-subagents' `scout`
on request), and a restart (as "Restart" above) followed by
reopening the session. It removes the sessions it creates. The restart test skips itself when another session was
written in the last 15 minutes.

**Still manual** (the suite cannot do them):
- the Cloudflare Access sign-in itself (the suite only checks that an anonymous request is redirected);
- signing in a non-seat subscription under Models, with the owner's own account.

**Rollback of the Claude path** (ADR 0047), in this order:
1. A PR removing the extension (and any packages) from `settings.defaults.json`. The seed removes only its own entries.
2. A PR reverting `llm-router-claude` to chat completions.
3. If wanted, `claude-native-config.py unplace --execute`.

Pi tolerates a leftover `extensions` path to a missing file.

**Egress** (from the pod, `node -e` with a 5 s timeout per URL):
- `https://platform.claude.com`, `https://api.anthropic.com`, `https://console.anthropic.com`, `https://claude.ai`: time out.
- `https://api.openai.com`, `https://github.com`: an HTTP status.
- `https://192.168.0.2:8006` (a LAN host): times out.

**Re-checking the Anthropic ranges** (do this when Pi or pi-web is upgraded, and if a Claude sign-in ever succeeds):
resolve `platform.claude.com`, `api.anthropic.com`, `console.anthropic.com` and `claude.ai`, and compare the addresses
with <https://platform.claude.com/docs/en/api/ip-addresses>. Any address outside `160.79.104.0/23` and
`153.61.224.0/22`, or a new published range, goes into the `except` list in `networkpolicy.yaml` and into
`scripts/tests/test_pi_web_manifests.py`. On 2026-12-11 all four resolved to `160.79.104.10`.

**Edge:** `just edge-smoke` expects `pi` to answer 302 to `sso.chifor.me` on the edge VIP. From outside,
`curl -sI https://pi.chifor.me` answers with a redirect to the `cloudflareaccess.com` login.

## Cloudflare

The Access app (`cloudflare_zero_trust_access_application.pi`) and the DNS record (`cloudflare_dns_record.edge["pi"]`)
are in `kubernetes/infra/cloudflare/`, applied by hand: the Access app first, then the record, each with `-target`
and a saved plan (`docs/runbooks/edge-ingress.md`). A record without its Access app would publish an ungated shell.
