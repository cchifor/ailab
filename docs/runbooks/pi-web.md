# Runbook: pi-web (Pi coding agent UI)

**<https://pi.chifor.me>**, namespace `pi-web`, manifests `kubernetes/apps/apps/pi-web/`. Upstream:
<https://github.com/agegr/pi-web> (MIT), a Next.js UI over the Pi coding agent. Decision record: ADR 0045.

> **Before signing anything in:**
> - **Never sign in an account that is an llm-router seat** (a ChatGPT login behind `pool-codex`, a Claude login behind
>   the router's Claude accounts). Two holders refreshing one login is the suspected cause of the 2026-09 Codex seat
>   revocations. Use an account that only pi-web holds.
> - **The "Anthropic (Claude Pro/Max)" sign-in fails by design.** Claude is reached only through llm-router (ADR 0045):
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
| `llm-router-claude` | chat completions | `opus`, `sonnet`, `haiku`, `fable` |
| `llm-router-codex` | Responses, `X-Router-Route: pool-codex` | `gpt-6-astra`, `gpt-6-sol`, `gpt-6-luna`, `gpt-5.6-luna` |

- The init container **replaces** these three providers and leaves every other provider in `models.json` alone. In
  `settings.json` it only fills in keys that are absent, so the owner's choices in the UI stick.
- A provider added by hand under one of these three ids is overwritten at the next start. Use another id.
- **Adding a router model:** add it to `seed/models.router.json`, extend `scripts/tests/test_pi_web_seed.py`, open a
  PR. The pod picks it up when it rolls (the ConfigMap name changes, so the merge rolls it).
- **Not offered (2026-12-11):** `gpt-6.1-sol`, `gpt-6.1-terra`, `gpt-5.6-sol`, `gpt-5.6-terra`. The router serves them
  by name from its pay-per-use OpenAI API account, which refused Pi's requests (Responses: `prompt_cache_key` and
  `include` unsupported; chat completions: an upstream 400 the router does not show). Re-test with
  `pi -p --model llm-router-codex/<id>` in the pod after a router change before seeding them.

### Adding a Claude subscription

Add it to **llm-router**, not here: a new account under the router's Claude subscription provider (the router
console, Settings → Plugins → provider-claude-subscription; `docs/runbooks/llm-router.md`). pi-web asks for Claude
by model name, so a new account in the router's Claude pool serves pi-web at once. A new Claude model *name* needs a
seed PR as above.

### Signing in another subscription (Codex, Copilot, Gemini, ...)

Models panel → the provider → sign in. The browser opens the provider's page; after approving, copy the **final URL**
(or the code it shows) and paste it back into pi-web. The callback cannot reach the pod directly, so the paste is the
normal path. Credentials land in `~/.pi/agent/auth.json` (mode 600) on the PVC and survive restarts and upgrades.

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
     `POST /admin/v1/keys/reveal/<revealId>`. Keep the token in memory only: never echo it, never write it unencrypted.
  2. Write the Secret and `sops --encrypt --in-place` it, with the age key from the main checkout's
     `kubernetes/infra/_out/age.agekey`. Decrypt once to check it round-trips.
  3. PR. After the merge, wait about a minute for the kubelet to update the mounted file, then
     `kubectl --context admin@ai -n pi-web delete pod -l app=pi-web` so Pi reads it again.
  4. `DELETE /admin/v1/keys/<old id>` once the new key shows in the journal. Update the id here and in ADR 0045.

## Upgrades

Renovate opens a PR for a new `ghcr.io/agegr/pi-web` tag. Read the upstream release notes, especially for a Pi
(`@earendil-works/pi-coding-agent`) version change. Both containers must carry the same image (the tests check this).
After the merge the pod rolls (`Recreate`, a few seconds down). Then run the verification below, plus one prompt per
provider (`pi -p` in the pod, below).

## Storage

`/home/node` is the PVC `pi-web-home` (20Gi, `qnap-iscsi`, RWO): sessions, `~/.pi/agent` (models, settings,
`auth.json`), the agent's working directories (`~/pi-cwd/<date>/`). `/tmp` (2Gi) and the Next.js cache (512Mi) are
`emptyDir`. The root filesystem is read-only.

Velero's schedules cover every namespace not excluded (`kubernetes/apps/backup/velero/helmrelease.yaml`): a nightly
file-system backup of the PVC kept 7 days, a weekly one kept 30. So **`auth.json`, with the sign-ins' refresh tokens,
is in those backups**, as every namespace's Secrets are. Signing a subscription out in pi-web does not remove it from
backups already taken; revoke it at the provider if that matters.

## Verification

```bash
K="kubectl --context admin@ai -n pi-web"
$K get pods                                            # pi-web-* 1/1 Running
$K logs deploy/pi-web -c seed-config                   # "providers ... merged ...", no error
$K exec deploy/pi-web -- sh -c 'ls -l ~/.pi/agent'     # models.json, settings.json: -rw-------
# One prompt per provider, from inside the pod (the same Pi as the UI):
for m in llm-router-local/qwen3.8-27b llm-router-claude/sonnet llm-router-codex/gpt-6-astra; do
  $K exec deploy/pi-web -- sh -c "cd /tmp && node /app/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js -p --no-session --model $m 'Reply with exactly: ok'"
done
```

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
