# ADR 0046: pi-web at pi.chifor.me, with Claude only through llm-router

**Numbered 0046 after merge:** it merged (#2288) minutes after ADR 0045 (SearXNG for Relay agents, #2285) and
first carried the same number.

**Status:** ACCEPTED (2026-12-11), owner-directed: *"install https://github.com/agegr/pi-web on ailab. add support for
using the models through llm router as well as adding new claude, codex, etc subscriptions. expose it under
pi.chifor.me. add it on https://home.chifor.me/"*. Design and plan: `docs/superpowers/specs/2026-12-11-pi-web-design.md`,
`docs/superpowers/plans/2026-12-11-pi-web.md`. Operations: `docs/runbooks/pi-web.md`.

**Related:** ADR 0029 and ADR 0030 (a Claude subscription is used only through the unmodified Claude Code, which is
what llm-router's Claude accounts are), ADR 0039 (dsh takes its models from llm-router; pi-web copies that shape),
ADR 0040 (edge ingress; pi is a tunnel host behind Cloudflare Access).

## Context

[pi-web](https://github.com/agegr/pi-web) (MIT) is a Next.js web UI over the Pi coding agent
(`@earendil-works/pi-coding-agent`). It runs sessions with a shell and file tools in its own container, and its Models
panel can sign in to provider subscriptions by OAuth. Its own login is one optional shared password.

The owner made three decisions in the design conversation:
1. **"c":** Claude is reached **only through llm-router**. Other subscriptions (ChatGPT/Codex, Copilot, Gemini and the
   like) may be signed into pi-web directly.
2. **Approach 1:** run the upstream image `ghcr.io/agegr/pi-web` as published and configure it at startup. No custom
   image, no patches.
3. **"b, all":** the router key has `routes: all`, the pay-per-use Anthropic API pool included. Per-token billing with
   no spend cap is accepted.

## Approaches considered

1. **The upstream image, configured at startup (chosen).** An init container merges the router providers into Pi's
   `models.json` and sets defaults in `settings.json` on the persistent home; the user's own providers and settings are
   kept. Upgrades are a Renovate digest bump.
2. **A patched image** that removes Pi's built-in Anthropic OAuth provider. This is the strongest UI-level block, but it
   means a build pipeline and a fork to rebase on every release, for a property the network can enforce.
3. **An edge rule** (block `/api/auth/login/anthropic` in Caddy). It does not work: the tunnel routes
   `pi.chifor.me` straight to the Service, past Caddy, and the sign-in's token exchange happens from the pod anyway.

## Decision

- **Workload** (`kubernetes/apps/apps/pi-web/`): one replica, `Recreate`, PSA `restricted`, read-only root, uid 1000,
  home on a 20Gi `qnap-iscsi` PVC at `/home/node`, `/app/.next` a writable copy so pi-web can replace the build's
  published preview-mode secrets. `PI_WEB_ALLOWED_HOSTS=pi.chifor.me`.
- **Models:** three providers seeded into Pi, all at `https://router.chifor.me/v1` with the key read from a mounted
  Secret file (`apiKey: "!cat ..."`): `llm-router-codex` (Responses, route `pool-codex`), `llm-router-claude`
  (`opus`, `sonnet`, `haiku`, `fable`, chat completions), `llm-router-local` (`qwen3.8-27b`, the default).
- **The router key:** `key_3dfcf9522542`, `routes: all`, expires 2027-12-11, escrowed only in
  `router-key.sops.yaml`.
- **Exposure:** `pi.chifor.me` in the Cloudflare tunnel, gated by a Cloudflare Access app (the `allow_me` policy,
  8h, `SameSite=Lax`), and an Authelia `admins` rule like dsh. pi-web's shared password stays unset: Access is the
  per-person gate.
- **Claude block = the pod's NetworkPolicy.** Egress is TCP 443/80 to the internet with the private and special ranges
  excepted, **and Anthropic's published ranges `160.79.104.0/23` and `153.61.224.0/22`**.
  - Pi 1.9 ships the "Anthropic (Claude Pro/Max)" sign-in and cannot drop it by configuration or extension:
    `provider-composer.ts:521` falls back to the built-in OAuth whenever an extension does not supply one.
  - The sign-in still opens claude.ai in the browser, but its token exchange (`platform.claude.com`) and every API call
    (`api.anthropic.com`) leave from the pod and are refused. No Claude credential is ever stored. An Anthropic API key
    fails the same way.
  - Claude-family models served under another vendor's plan (GitHub Copilot, say) are that vendor's product and stay
    allowed, like the other subscriptions.

## Consequences

- **Scope of the block.** It stops *direct* connections to Anthropic, which is what the normal sign-in and an API key
  need. It is not a barrier against code in the pod that deliberately relays through a third party: the pod has
  general HTTPS egress, which the subscriptions and the agent's shell (npm, git, fetches) require.
- **Address drift.** If Anthropic serves from an address outside the published ranges, the block leaks until the
  policy is updated. There is no alert; the runbook's verification re-resolves the four hostnames. A Cilium FQDN
  rule cannot express an egress deny, so CIDRs are the mechanism.
- **Subscriptions signed in here** live in `~/.pi/agent/auth.json` on the PVC. An account that is also an llm-router
  seat must never be signed in here. The estate lost Codex seat logins to server-side revocation twice (2026-09-21,
  09-29), with a second holder refreshing the same login the suspected cause. The runbook says so first.
- **Router models not offered:** the router answers `gpt-6.1-sol`/`-terra` and `gpt-5.6-sol`/`-terra` by name from
  its pay-per-use OpenAI API account, which refused Pi's requests on 2026-12-11. They are not seeded until that works.
- **Spend:** the all-routes key can reach `pool-claude-api`, billed per token with no cap (decision 3).
