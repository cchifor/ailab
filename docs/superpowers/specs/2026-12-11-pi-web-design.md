# pi-web on ailab: design

**Date:** 2026-12-11. **Status:** draft for the owner's approval.
**Upstream:** https://github.com/agegr/pi-web (MIT). It is a Next.js browser UI for the Pi coding agent, `@earendil-works/pi-coding-agent` 1.9.0.

## Intent

The owner asked for four things on 2026-12-11:

1. Install pi-web on ailab.
2. Let it use the models on llm-router.
3. Let it add new Claude, Codex and other subscriptions.
4. Serve it at `pi.chifor.me` and link it from `home.chifor.me`.

The owner did not say why. Nothing below depends on a reason the owner has not given.

**Owner decisions made in the conversation (2026-12-11):**

- **Subscriptions (answer "c").** Claude is reached only through llm-router. Other providers (ChatGPT/Codex, GitHub Copilot, Google AI Ultra and the like) may also be signed into pi-web directly.
- **Build (approach 1).** Run the upstream image and configure it at startup.
- **Router key scope ("b, all").** The key gets `routes: all`, like dsh's, including the pay-per-use Anthropic API pool `pool-claude-api`. The owner accepted per-token billing with no spend cap, so Claude keeps working when the subscription seats are at their limits, and routes added later are covered automatically.

## Goals

- **G1.** `https://pi.chifor.me` serves pi-web behind the same outside gate as dsh: Cloudflare Access, with Authelia as the identity provider and the `allow_me` policy.
- **G2.** pi-web's model picker lists llm-router's models in three providers (Codex, Claude, local) on one all-routes router key.
- **G3.** The Models panel can sign in to non-Anthropic subscriptions, and those credentials survive pod restarts and image upgrades.
- **G4.** A Claude subscription cannot be used from pi-web.
- **G5.** A "Pi" tile appears in the AI section of `home.chifor.me`.

## Non-goals

- No cluster credentials (no ServiceAccount token) and no Gitea credentials for the agent. These can be added later as a separate decision.
- No image of our own, and no patches to pi-web or Pi.
- No change to llm-router's code or manifests.
- One user (the owner), one replica.
- No LAN-direct path (`lan_dns`) at first. dsh has none either.

## Anti-goals (a failure even if everything else works)

- A Claude subscription token used by anything other than the unmodified Claude Code. This is the owner's rule of 2026-11-05 and the finding of ADR 0029/0030.
  - *Reading (my call):* this concerns **Anthropic subscription credentials**, not every Claude-family model. GitHub Copilot or another provider that serves Claude models under its own plan is that provider's product, and stays allowed with the other subscriptions the owner named.
- pi-web reachable from outside without Access. It is a shell with the owner's subscription tokens in it.
- The router key in git in plaintext, or printed in a transcript or log.

## Facts the design rests on (verified 2026-12-11 unless marked)

**pi-web**
- Image: `ghcr.io/agegr/pi-web`. Tags run to `0.22.0` / `0.22` / `latest`, multi-arch, `node:22-bookworm-slim`.
- Runs as `USER node` with `HOME=/home/node`. It installs `bash git openssh-client ca-certificates`, exposes `30141` and starts with `node bin/pi-web.js`. The image sets `PI_WEB_HOSTNAME=0.0.0.0` and `PI_WEB_NO_OPEN=1`.
- Environment it reads:
  - `PI_WEB_ALLOWED_HOSTS`: exact hostnames. Other Hosts get 403 on the API.
  - `PI_WEB_PASSWORD`: optional, one shared password.
  - `PI_WEB_IDLE_TIMEOUT_MS`: a **session** sleeps after 600000 ms idle by default and restarts on its next use; `0` keeps every session loaded. *(Corrected in the final review; the first draft said the server exits.)*
  - `PI_WEB_SKIP_VERSION_CHECK`, and `PI_CODING_AGENT_DIR` (default `~/.pi/agent`).
- State on disk:
  - `~/.pi/agent`: `auth.json` (credentials), `models.json`, `settings.json` (also the `deviceId` that ChatGPT sign-in needs), `sessions/`, and installed extensions.
  - `~/pi-cwd` (new-session directories) and `~/.agents/skills`.
- Sessions record absolute working-directory paths, so mount paths must stay the same over time.
- Streaming is SSE (chat, terminal, file watch). No WebSocket was found. All state lives in one process and uses `proper-lockfile`, so the deployment runs one replica with the Recreate strategy.
- **Sign-in works behind a proxy.**
  - `GET /api/auth/login/<provider>` streams the OAuth flow over SSE.
  - For providers whose redirect goes to a local callback server, the user pastes the final URL or code. It reaches the waiting flow through `POST /api/auth/login/<provider>` (`app/api/auth/login/[provider]/route.ts`).
  - Device-code providers (Copilot, Kimi, xAI, Meta) show a code.
- Pi 1.9's subscription list: ChatGPT (`openai`, `openai-codex`), `github-copilot`, `google-ai-ultra`, `kimi-coding`, `meta`, `xai`, and the API-key plans (`packages/coding-agent/docs/subscriptions.md`).

**Claude in Pi**
- Pi 1.9 still ships the built-in "Anthropic (Claude Pro/Max)" OAuth (`packages/ai/src/auth/oauth/anthropic.ts`), and pi-web lists it.
- Pi has no setting that disables a built-in provider.
- An extension cannot remove the built-in OAuth either. `provider-composer.ts:521` falls back to the built-in method whenever the extension declares none.
- So the Claude block cannot be done by configuration inside the app.
- **Where the sign-in calls:** Pi's Claude sign-in authorizes at `claude.ai/oauth/authorize` (in the owner's browser), then exchanges the code from the pod at `https://platform.claude.com/v1/oauth/token`, and calls `api.anthropic.com`.
- On 2026-12-11 `platform.claude.com`, `api.anthropic.com`, `console.anthropic.com` and `claude.ai` all resolved to `160.79.104.10` (checked at 1.1.1.1), which is inside `160.79.104.0/23`. So a CIDR block stops both the token exchange and the API calls.

**Edge**
- `apps/edge/cloudflared.yaml` routes each tunnel hostname straight to its Service. Caddy's `edge_authelia` forward_auth is not on the tunnel path. For the tunnel-mode hosts dsh, k8s and hubble, the gate from outside is Cloudflare Access (`kubernetes/infra/cloudflare/access.tf`, with Authelia as its identity provider).
- **This is why the Claude block moved from the edge, as proposed in conversation, to the pod's network policy (see G4 below).**
- `kubernetes/edge/hostnames.yaml` plus `just edge-render` produce the Caddyfile and `kubernetes/edge/dns-records.json`.
- The Cloudflare DNS record and Access app only exist once someone applies `kubernetes/infra/cloudflare` by hand with OpenTofu. A plain plan is not clean, so use `-target`. Rendering is not applying (memory: private-edge-host-needs-cloudflare-apply).

**Router**
- `llm-router-edge`'s NetworkPolicy admits only the `edge` namespace, so in-cluster clients reach the router through `router.chifor.me` on the edge VIP `192.168.0.51`.
- The `router` host has `cluster_access: true`, which admits the pod CIDR on the direct listener. Talos host entries should resolve `router.chifor.me` to the VIP for pods; **the builder confirms this from a pod.**
- The provider split, from ADR 0039 (measured then, re-check against `/v1/models`):
  - Codex speaks `openai-responses`, with header `X-Router-Route: pool-codex`.
  - *Measured during implementation with the pi-web key, through Pi 1.9:* `pool-codex` serves `gpt-6-astra`, `gpt-6-sol`, `gpt-6-luna` and `gpt-5.6-luna`. The router also answers `gpt-6.1-sol`/`-terra` and `gpt-5.6-sol`/`-terra` by name, from its pay-per-use OpenAI API account, but that account refused Pi's requests (Responses: `prompt_cache_key` and `include` unsupported; chat completions: an upstream 400 whose body the router hides). Those four are not seeded; the runbook says how to add them once they work.
  - Claude and the local models speak `openai-completions` only; they fail on Responses.

**Anthropic addresses**
- `platform.claude.com/docs/en/api/ip-addresses` (read 2026-12-11) lists `160.79.104.0/23`, `153.61.224.0/22` and `2607:6bc0::/48` as the inbound ranges for the Claude API, Claude Console and claude.ai.

## Approaches considered

1. **Upstream image, configured at startup.** *Picked by the owner.*
   - How it works: the published image, pinned by tag and digest and moved by Renovate. A startup step writes the router providers. A volume keeps sign-ins, sessions and workspace.
   - Gains: no build to maintain, and an upgrade is a one-line diff.
   - Costs: the agent gets only upstream's tools (bash, git, ssh, node). No Python or ripgrep unless the agent installs them into its home directory.
2. **Our own image built on top of upstream.**
   - Gitea CI builds it and pushes it to `registry.chifor.me`, with extra tools, the router config baked in, and the Claude sign-in hidden by a patch.
   - Gains: a richer agent toolbox.
   - Costs: we own a pipeline, and pi-web ships about weekly, so the patch has to be re-checked on every bump.
3. **npm install onto a volume, the way dsh does it.**
   - dsh installs that way only because dsh had no published image. pi-web has one, so this approach is all cost.

## Design

### Workload: `kubernetes/apps/apps/pi-web/`, namespace `pi-web`

Listed in `kubernetes/apps/apps/kustomization.yaml`. No new Flux Kustomization is needed, so the `EXPECTED_LOCAL_PATHS` allowlist does not change.

**Deployment `pi-web`**
- `replicas: 1`, `strategy: Recreate`.
- Image `ghcr.io/agegr/pi-web:0.22.0@sha256:<digest>`. Tag and digest together, so Renovate tracks the tag.
- Pod security:
  - uid/gid 1000 (`node`), `runAsNonRoot`, `allowPrivilegeEscalation: false`, all capabilities dropped, `seccompProfile: RuntimeDefault`.
  - `automountServiceAccountToken: false`, because of the cluster-credentials non-goal.
  - `readOnlyRootFilesystem: true` if pi-web runs with it (home on the volume, `emptyDir` at `/tmp`). Otherwise false, with the reason in a comment. *(Builder's call.)*
- Environment:
  - `PI_WEB_ALLOWED_HOSTS=pi.chifor.me`
  - `PI_WEB_IDLE_TIMEOUT_MS` left at its default (see above).
  - `PI_WEB_SKIP_VERSION_CHECK=1`, since the image cannot self-update.
  - No `PI_WEB_PASSWORD`. *(My call, matching dsh.)* Access is the per-person gate and the NetworkPolicy admits only the edge. A second shared password adds a login that identifies nobody. If the owner wants it as defence in depth, it is one SOPS field and one env var.
- Probes: `tcpSocket` on 30141. pi-web's Host check can 403 a kubelet `httpGet` that carries the pod IP as Host. *(The builder may use an `httpGet` with a Host header if one passes.)*
- Resources: start at requests `250m`/`1Gi` and limits `2`/`4Gi`, then tune from the first real sessions. The agent runs builds and tests. *(Builder's call.)*

**Volume**
- One PVC `pi-web-home`, `qnap-iscsi`, 20Gi, mounted at `/home/node`. It holds `.pi/agent`, `pi-cwd`, `.agents` and any repos the agent clones.
- *(My call.)* `qnap-iscsi` is Retain and not pinned to a node, and the estate keeps app state there (gitea, relay). `local-path`, which dsh-home uses, pins the pod to one node.
- Losing the volume costs re-signing-in and the session history, nothing else.

**Startup step `seed-config` (initContainer, same image)**
- Merges the three router providers (`llm-router-codex`, `llm-router-claude`, `llm-router-local`) into `~/.pi/agent/models.json`.
- Every boot it overwrites only those three keys. Anything else in the file stays, including providers the owner adds by hand.
- It sets a default model in `settings.json` only when none is set: `llm-router-local/qwen3.8-27b`, ADR 0039's default.
- The source is a file in git, put into a ConfigMap by `configMapGenerator`, so a change rolls the pod.
- The providers' `apiKey` is `!cat '/run/secrets/pi-web/router-key'`. Pi documents `!command` keys (`docs/models.md`). A file keeps the key out of the process environment, though the agent's shell can still read it like any file the agent can see. That is inherent: the agent can also read `auth.json`.
- The model lists come from the router key's `/v1/models` at build time, split by protocol as in ADR 0039. Image-generation models are left out. When the router's catalog changes, the lists change by PR. *(Builder's call: whether Pi's openai-compatible providers can discover models dynamically instead.)*
- The merge must not clobber a valid `models.json`, and must fail loudly on an unparseable one rather than overwrite it.

**Service `pi-web`**: ClusterIP, port 80 → 30141.

### Network policy (G4 is enforced here)

- Default-deny in both directions for the pod.
- **Ingress:** only the `edge` namespace's `cloudflared` and `edge-proxy` pods, on 30141 (as dsh).
- **Egress:**
  - DNS to kube-dns.
  - TCP 8443 to the `edge` namespace's `edge-proxy` pods, for `router.chifor.me`. Pods resolve that name to the VIP, and Cilium turns the connect into one to an edge-proxy pod, so a rule naming the VIP's address never matches (`kubernetes/apps/apps/edge/proxy/cluster-egress.yaml`, `scripts/edge/audit-cluster-callers.py`). *(Corrected during implementation; the first draft said `192.168.0.51/32:443`.)*
  - TCP 443 and 80 to `0.0.0.0/0`, with dsh's private and special ranges excepted, **and also Anthropic's `160.79.104.0/23` and `153.61.224.0/22`**.
- The cluster is IPv4-only (*builder confirms*), so the IPv6 range has no path. If it does have one, deny it too.
- **Effect:**
  - A Claude Pro/Max sign-in still appears in the Models panel and still opens claude.ai in the owner's browser. The pod's token exchange then fails, so no Claude credential is ever stored.
  - An Anthropic API key in pi-web fails the same way. That fits "Claude only through the router".
  - The block also covers the agent's own shell: it applies to anything in the pod, not just the UI.
- **Scope, stated (from the codex plan review):** the policy blocks *direct* connections to Anthropic, which is what the built-in Claude Pro/Max sign-in and an Anthropic API key need. It is not a barrier against deliberate bypass from inside the pod: the pod has general HTTPS egress, so code running there could reach Anthropic through some outside relay, and the policy only sees the relay's address. G4 is about the owner not being *able to* sign a Claude subscription into pi-web by its normal paths, not about containing hostile code in the pod. Containing that would mean dropping general egress for an allowlist or a mediating proxy, which takes away the subscriptions and the agent's shell (npm, git, web fetches) that pi-web is for.
- **Gap, stated:** if Anthropic adds an address outside the published ranges, the block leaks until the list is updated. The runbook links the page. A Cilium `toFQDNs` deny is not available for egress-deny rules, so CIDR is the mechanism.
  - *(My call)* No alert for that drift. The runbook's verification re-resolves the four hostnames, and anything outside the ranges means the policy needs updating.

### Edge

- **`kubernetes/edge/hostnames.yaml`:** a `pi` entry next to `dsh`, then `just edge-render`, with the rendered Caddyfile and `dns-records.json` committed.
  - `exposure: public`, `edge: tunnel`, `auth: authelia`, `authelia_group: admins`, `access_gated: true`, `lan_dns: false`.
  - Backend `http://pi-web.pi-web.svc.cluster.local:80` with no Host override: pi-web's own Host check needs `pi.chifor.me`.
  - Smoke `{status: 302, location_contains: "sso.chifor.me"}`.
- **`kubernetes/apps/apps/edge/cloudflared.yaml`:** `pi.chifor.me → http://pi-web.pi-web.svc.cluster.local:80`, with no `httpHostHeader`. Roll cloudflared the way the file's revision annotation says.
- **`kubernetes/infra/cloudflare/access.tf`:** an Access application for `pi.chifor.me`, `allow_me`, `session_duration = "8h"`, like dsh (a shell-class blast radius).
- **Apply order, by hand, after the Flux side is live:**
  1. The Access application first.
  2. Then the DNS record, using `-target` with a saved plan.
  3. Then compare `dns-records.json` with the state, so the record is not left declared but never applied.

### Subscriptions signed in directly (G3)

- **Use accounts that are not llm-router seats.** *(My call; the owner can override.)*
  - The estate lost Codex seat logins to server-side revocation twice (2026-09-21, 09-29). A second holder refreshing the same login is the suspected cause, though unproven. The standing rule since then is that hosts never hold a refresh token.
  - A ChatGPT account that already serves `pool-codex` must not also be signed in here. The runbook says so first, and the owner's verification uses a non-seat account.
- **Adding a Claude subscription** (intent 3, under answer "c") means adding the account to llm-router through its console.
  - pi-web's `llm-router-claude` provider asks for Claude by model name (`opus`, `sonnet`, `haiku`, `fable`, as in ADR 0039), so a new account in the router's Claude pool serves pi-web with no change here.
  - The runbook links the router runbook's section on adding accounts.
  - A new model *name* on the router needs a one-line PR to the seed file.

### Router key

- One key, `pi-web all routes (ailab pi.chifor.me, ns pi-web)`: `routes: all` (owner decision; it includes `pool-claude-api`, billed per token, uncapped), 365 days, created with the router admin API exactly as ADR 0039 created dsh's. No `defaultRoute` is needed; the Codex provider sends `X-Router-Route`.
- It goes straight from the API response into a SOPS-encrypted Secret, `apps/pi-web/router-key.sops.yaml` (field `router-key`), and is never echoed.
- Secrets are SOPS + age per CLAUDE.md. *(My call: dsh uses OpenBao + ESO, which needs a provisioning Job, policy and role; that is a lot for one key whose rotation is a yearly PR.)*

### Homepage (G5)

- `apps/homepage/configmap.yaml`, `services.yaml`, AI section, after DeepSeek Harness: `Pi`, `href: https://pi.chifor.me`, `description: Pi coding agent (llm-router + own subscriptions)`, an icon that resolves.
- No `siteMonitor`, on dsh's precedent: the origin is gated, and the homepage pod has no NetworkPolicy path to it.

### Documentation

- **ADR 0045** *(0046 as merged: 0045 was taken by #2285)*, "pi-web on ailab; Claude only through llm-router, enforced at the network". It records the owner's two decisions, the three approaches, why the block is a NetworkPolicy and not the edge or the app, and the known gap.
- **Runbook `docs/runbooks/pi-web.md`:**
  - Access and the sign-in flow (paste the final URL).
  - Which subscriptions work and why Claude fails.
  - Upgrades (Renovate PRs, and reading the release notes for state-format changes).
  - Rotating the router key.
  - The storage posture.
  - Verification commands.

## Verification (what "done" means)

1. Flux reconciles. The pod is Ready and survives one restart with `models.json`, `auth.json` and the sessions intact.
2. Through `kubectl port-forward` with `Host: pi.chifor.me`, pi-web's API lists the three router providers. A one-line prompt succeeds on one model from each of them (Codex, Claude, local), and the router's trajectories show the pi-web key.
3. From inside the pod:
   - `platform.claude.com` (the token exchange), `api.anthropic.com`, `console.anthropic.com` and `claude.ai` time out.
   - `api.openai.com`, `github.com` and `router.chifor.me` connect.
   - `router.chifor.me` resolves to `192.168.0.51`.
4. `scripts/edge/smoke.py` passes for `pi` (302 to sso). After the Cloudflare apply, `https://pi.chifor.me` from outside lands on the Access login.
5. The owner's own checks, which cannot be scripted because the sign-ins are theirs:
   - Sign in through Access.
   - Run a session on a router model.
   - Sign in one non-Claude subscription (for example Codex) and use it.
   - Optionally see that the Claude Pro/Max sign-in fails.
6. The `home.chifor.me` tile links to pi.

## Left to the builder

- The exact model lists, resources, the probe type, and `readOnlyRootFilesystem` (with any `.next/cache` or other write paths it needs).
- Renovate's handling of a tag+digest ghcr pin, and whether it needs a rule.
- Whether an optional Gatus endpoint is worth adding. Gatus can only see the Service, which needs a NetworkPolicy door.
- How cloudflared picks up the new ingress rule (the revision annotation).

## Owner actions (manual by nature)

- Sign in at `https://pi.chifor.me` (Access).
- Sign in to any extra subscriptions in pi-web's Models panel.
- Approve the PR, per the forge's branch protection.
