# Runbook — internet exposure (Cloudflare Tunnel)

> **Target architecture: ADR 0040 (accepted 2026-10-27).** The web hostnames are moving to an in-cluster
> edge proxy, reached directly (the gateway forwards 443) or through this tunnel, chosen per host in
> `kubernetes/edge/hostnames.yaml`. **Until its phase P5 lands, the tunnel routing below is still the live
> path** and this runbook stays the operational procedure; `docs/runbooks/edge-ingress.md` marks which
> steps each phase delivers.

The model (chosen 2026-06-14; admin UIs moved public 2026-06-18, PR #24 — see ADR 0007):
- **Public** (via Cloudflare Tunnel + Cloudflare Access — no open ports, no port-forwarding). Access
  policies are codified in `kubernetes/infra/cloudflare/access.tf` (every app default-deny → `allow_email`):
  - App surface: `chat` → Open WebUI, `grafana`, `api` → LiteLLM, `home`/`sso`/`status`, `git` (Gitea,
    own auth), `vault` (Vaultwarden, own auth; `/admin` path-gated), `ntfy` (own token auth).
  - Admin / cluster UIs (Access-gated): `k8s` (Headlamp), `hubble`, `dw1/2/3` (dev shells), and — **new
    in #24** — `proxmox`, `qnap`, `prometheus`, `alertmanager`.
- There is no second, private path from outside. The first design had one, a Tailscale mesh; it is removed (ADR 0007,
  amendment of 2026-12-30).

> **Threat model for the WAN admin UIs (#24):** Proxmox + QNAP have their OWN logins, so Cloudflare
> Access is defense-in-depth in front of them. **Prometheus + Alertmanager have NO native auth**, so
> Access is the SOLE gate — an Access compromise can read all metrics and, worse, **silence every alert**.
> Today that gate is single-factor (email OTP); these two are given a short Access session as partial
> mitigation. Accepted for now; the hardening roadmap (IdP-backed MFA; replacing origin `noTLSVerify`
> with the pinned LAN CA) is tracked in **ADR 0007**.

IaC is scaffolded under `kubernetes/apps/apps/edge/` (cloudflared) and
`kubernetes/apps/apps/ai/litellm-secret.sops.yaml` (API master key). It is **committed but NOT yet
wired into Flux** (`apps/kustomization.yaml` does not list `edge`) so the live cluster is unaffected
until the credentials below exist. Once you complete the steps and hand over the tokens, the operator
(me) creates the SOPS secrets, adds `- edge` to the kustomization, applies, and validates.

---

## What you set up (one-time) and hand over

### Cloudflare (domain + tunnel + access)
Prereq: **`chifor.me` is a zone on your Cloudflare account** (its nameservers point to Cloudflare).

1. Install `cloudflared` locally and create a **named tunnel** (this is the IaC-friendly "locally-managed"
   tunnel — routes live in git, not the dashboard):
   ```bash
   cloudflared tunnel login                      # browser auth, pick the chifor.me zone
   cloudflared tunnel create ailab               # -> prints a Tunnel ID (UUID) + writes a credentials JSON
   #   credentials file: ~/.cloudflared/<TUNNEL_ID>.json
   cloudflared tunnel route dns ailab chat.chifor.me
   cloudflared tunnel route dns ailab grafana.chifor.me
   cloudflared tunnel route dns ailab api.chifor.me
   ```
2. **Cloudflare Access** (SSO gate) — in the Zero Trust dashboard, add a self-hosted Access application
   for each hostname (chat/grafana/api.chifor.me) with a policy allowing your email (or Google/GitHub IdP).
   This is what authenticates public visitors before they reach the tunnel.
   - Note: `api.chifor.me` is for programmatic OpenAI calls — gate it with a **service token** (Access)
     *and* it also requires the LiteLLM master key (below). For browser SSO use chat/grafana.

**Hand over:** the **Tunnel ID** (UUID) and the **credentials JSON** file contents
(`~/.cloudflared/<TUNNEL_ID>.json`). The JSON is a secret → it goes into a SOPS-encrypted secret.

---

## What the operator does once you hand over the tokens

1. **SOPS secrets** (encrypted to the repo's age recipient, committed):
   - `kubernetes/apps/apps/edge/cloudflared-creds.sops.yaml` — Secret `cloudflared-creds` (ns `edge`),
     key `credentials.json` = the tunnel JSON.
   - `kubernetes/apps/apps/ai/litellm-secret.sops.yaml` — already generated (random master key); wire it
     into `litellm` (env `LITELLM_MASTER_KEY`) + Open WebUI (`OPENAI_API_KEY`) so `api.chifor.me` is authed.
2. Fill the **Tunnel ID** into `kubernetes/apps/apps/edge/cloudflared.yaml` (ConfigMap `config.yaml`).
3. Wire `- edge` into `kubernetes/apps/apps/kustomization.yaml`, add the master-key secret to the `ai`
   kustomization, `git push`, `flux reconcile`.
4. **Validate:** `cloudflared` pods Ready + tunnel "HEALTHY" in the CF dashboard; `https://chat.chifor.me`
   loads Open WebUI behind Access; `https://grafana.chifor.me` loads Grafana; `api.chifor.me/v1/models`
   returns the models with the master key.

---

## Notes / caveats
- **`cloudflared` image is on Docker Hub** (`cloudflare/cloudflared`) — heed the Docker Hub rate-limit
  follow-up (`docs/k8s-followups.md` #3); pre-pull or add a mirror if the pull 429s.
- The cloudflared tunnel egresses **outbound only** (no inbound ports) — it dials Cloudflare, so it works
  behind NAT with no router config.
- Routes are in git (`cloudflared.yaml` ingress rules); **Access policies are codified** in
  `kubernetes/infra/cloudflare/access.tf` (Cloudflare Terraform provider) — every app default-deny gated
  to `allow_email`, with `dns.tf` depending on the apps so Access enforces before each hostname resolves.
